# Anniversary Guestbook

Under each released chapter of the [Anniversary Hub](anniversary.md), a linked member can leave one short answer to that entry's question. It is a **time capsule**: the answer, the question, their PSN ID and the date, as they were that day. The founder reads every answer before it is public. There is no editing, replying, voting or sharing, and signing has nothing to do with unlocking trophies.

> **This repository is public and the campaign is a surprise until each release.** Never commit campaign questions or members' answers. Tests use the placeholders in `tests/guestbook_helpers.py`.

Both switches start off. With them off the Journey is the page it was before, for one extra small lookup on each chapter that has a question.

## Architecture Overview

**The guestbook asks the anniversary what is released.** `rules.find` calls `Campaign.released`, the Journey's own rule, on every read and every press. So an entry can be signed from the second it opens, earlier entries can be caught up at any time, the last two open together and are signed apart, and taking an entry down closes its guestbook at once. The team preview is never consulted. Locked, unfinished, without a question and never real all give the same 404.

**An entry without a question has no guestbook.** Leaving **Discussion prompt** blank is how to leave one out.

**A signature is a copy, not a link.** The row holds the words, the question, the PSN ID and the US Eastern date exactly as the member saw them in the preview. It is shown as "Signed as [name] on [date]", in plain text. Renaming, going private, unlinking or linking another PSN account changes nothing about it. Nothing here is read or written when they do: no sync, signal, trigger or profile screen knows the guestbook exists.

**It belongs to the website account.** One live signature per account and entry. The same PSN ID can appear twice if two accounts held it in turn. Withdrawing takes the website account alone, with or without a PSN account.

**PSN is asked twice, and then forgotten.** At the preview and at the signing the member needs a linked, synced PSN profile with public history, as our own database has it now. The sealed preview carries a one-way code of which PSN account it was, so that another account behind the same name has to look again. The signature keeps neither the code nor the account number.

**An agreement is good once, for what was on the screen.** The preview comes back sealed (`django.core.signing`) with everything that was agreed to. A different name, PSN account, question or date at the last press, or a recovery in between, shows a fresh preview with the box unticked. Changed consent wording, or six hours, asks for a new preview. A preview of an earlier try is refused. Only a member's newest preview of an entry counts. Which one that is stands in the database (`OpenPreview`, never the words) and is used up in the same transaction that writes the signature, so the cache has no say.

**An answered question stays.** From the first answer on, waiting and closed ones included, the campaign's form refuses to change that entry's question. There is no way around it in the form. An answer is never shown under words it did not answer, and an entry whose words were changed some other way takes no signatures until the old ones are back.

**Closed means erased.** Declining, withdrawing and taking down wipe the answer, the PSN ID and when it was signed, and delete every report about it, in the same write. A database constraint refuses a closed row that still has its words. No copy is kept, of abusive answers included. What stays is the entry, the question, the outcome, when that was and the account, which is what counts a member's tries.

**The database erases with the account.** Signatures, previews and reports hang on the account by the database's own `ON DELETE CASCADE`, so older code after a rollback erases them too. If it fails, the whole deletion is undone, the member is told nothing was deleted and can try again, and `Account deletion FAILED` is logged as an error with the account's number and nothing it wrote.

**An agreement is no older than the last recovery.** See [Restoring the database](#restoring-the-database).

**A decision is about what the founder read.** Each row on the list sends back the version it showed and its newest report on the page. Anything that changed since is left alone, and a later report stays open. There is no "select all", on one page or across them.

**No other page needs it.** The Journey, Settings and the campaign's admin ask through `rules.briefly`, which waits for a lock for half a second at most. If the tables are missing, locked or failing, the chapter shows without a guestbook, Settings without its row, and the campaign's form saves everything but a changed question.

## File Map

| File | Purpose |
|------|---------|
| `guestbook/models.py` | The switches, signatures and reports, and what counts as public |
| `guestbook/rules.py` | Which entries have a guestbook, whether it is open, when it closes |
| `guestbook/services.py` | Preview, sign, agree again, withdraw, approve, decline, take down, report |
| `guestbook/text.py` | What an answer may contain, and how it is counted |
| `guestbook/migrations/0001_time_capsule.py` | Every table, and the links that erase with the account. All or nothing |
| `recover_guestbook` | Makes it safe to open again after the database was restored |
| `guestbook/views.py`, `templates/guestbook/` | The guestbook, a member's own signatures, withdrawing, reporting |
| `guestbook/admin.py` | The switches and the founder's queue |
| `static/js/guestbook.js`, `static/css/components/guestbook.css` | Count, focus and failure messages; styling |
| `templates/anniversary/_journey.html` | Where it sits under a chapter |

## Key Flows

### Signing

| Address | Shows |
|---------|-------|
| `/anniversary/2027/guestbook/3/` | One entry's guestbook (0 is the opening, 8 the Platinum). The Journey loads it once the reader scrolls to it |
| `/anniversary/2027/guestbook/mine/` | A member's own signatures. Linked from their Settings page |
| `/anniversary/2027/guestbook/mine/<id>/withdraw/` | Asks, then erases |
| `/anniversary/2027/guestbook/report/<id>/` | Report a public signature |

1. The member writes up to 160 characters of plain text and presses **Preview**. The words are not stored.
2. The preview shows the answer, the PSN ID and the date exactly as they would appear, and says that it becomes public and stays in the archive.
3. They tick the box and press **Sign**. If anything they saw changed in between, midnight in the East included, they see a fresh preview first.
4. It waits for review. Only they and the founder can see it.

Who can sign: a signed-in member with a linked PSN profile that has synced, a public trophy history, and no `all_ugc` restriction.

| After | The member can |
|-------|----------------|
| Signing | Withdraw |
| A decline, or withdrawing | Sign that entry once more, until signing closes |
| A second decline or withdrawal | Nothing more on that entry |
| A take-down | Nothing more on that entry |
| A change of PSN ID, link or privacy, or another PSN account | Withdraw, as before. The signature stays as it was |
| The database being restored from a backup | Agree to the same signature again, even after closing and without a PSN account. It waits for review |

### Switching on

Django admin, **Guestbook switches** (site owner only). Add the row once, then:

| Switch | On | Off |
|--------|----|----|
| **Accepting signatures** | Members can sign released entries | Nobody can sign. Withdrawing and reporting still work |
| **Showing signatures** | Approved ones are public | None are public. Approvals are kept |

**Signing closes by itself** at the end of January 31, 2027, Eastern: the first closed moment is February 1, 00:00 in New York, 05:00 UTC (`rules.CLOSES_AT`). It is one fixed time. Nothing moves it: not switching on late, a pause, a last trophy that is late or unfinished, the archive, or the homepage card ending. Until then every released entry can be caught up, and the form says so from the first day. **A pause costs members that time.**

The deadline is checked at the preview, at the last press, and once more after the signature is written, so a press that waited past midnight leaves nothing behind. It stops new signatures only. What was signed in time can still be approved afterwards, and keeps its date. Reading, reporting, taking down, withdrawing, deleting an account and agreeing again after a recovery go on as before. Whoever withdraws after the deadline cannot sign again, and the page says so first.

### A question stays once it is answered

The campaign's form refuses a changed **Discussion prompt** once that entry has an answer, and says what the question was. Every other field still saves. Settle the questions, spelling included, before switching **Accepting** on. Change one in a save of its own, without a picture: nobody can sign, withdraw or delete an account until that save is done.

If an entry is deleted and entered again, its answers are hidden until it asks the same question word for word, and the form takes no other.

### Reviewing

The founder reads the list twice a day while signing is open, at about 10 AM and 7 PM Eastern. If it cannot be read, switch **Accepting** off until it can. Nothing tells the founder about a new answer or report, and nothing tells a member about a decision: they see it on the entry and on **Your signatures**.

Django admin, **Signatures**. The list opens on what is waiting, longest wait first. **Public now** is exactly what anyone can read at that moment, switches and release included.

| Action | Does |
|--------|------|
| **Approve** | Makes it public while **Showing** is on. Refused if the member withdrew, has to agree again after a recovery, or its question is not on the entry |
| **Decline and erase** | For one still waiting. Asks first |
| **Take down and erase** | For one already approved. Asks first. Deletes its reports too, any that came in meanwhile included: what they were about is gone |
| **Keep, and mark reports as dealt with** | Leaves it up, and erases what the reports shown on the page said |

Nothing in the list can be edited, added or deleted. Reports never hide anything by themselves. The admin's history keeps who decided and when, never the words.

To stop one member from signing at all, apply the **All user-submitted content** restriction on their staff page. It hides nothing already published.

### Turning it off, and rolling back

| To undo | Do this |
|---------|---------|
| One signature | Take it down |
| Everything public, now | Switch **Showing** off |
| New signatures, now | Switch **Accepting** off |
| The code | Switch both off, then revert and deploy. **Leave the tables in place** |

**While older code runs** nothing is shown, and members have no page to withdraw on. The privacy policy still promises it, so do it for them on request, as soon as it is asked. Find the account by the address they write from, then, in `python manage.py dbshell`:

```sql
BEGIN;
DELETE FROM guestbook_signaturereport WHERE signature_id IN (SELECT id FROM guestbook_signature WHERE user_id = <account> AND position = <entry>);
UPDATE guestbook_signature SET status = 'withdrawn', text = '', shown_as = '', signed_on = NULL, consented_at = NULL,
       decided_at = now()
 WHERE user_id = <account> AND position = <entry> AND status IN ('pending', 'approved');
COMMIT;
```

Deleting an account erases everything by itself, under any version of the code. Older code also lets an answered question be changed. Its answers are then hidden, and that entry cannot be signed, until the old words are put back. So when the guestbook is deployed again, look at **Hidden** in the list first and put back any question it shows. Then switch it on.

### Restoring the database

A backup can hold words that were since erased, previews that were since used, and switches that were on. Nothing can tell that a restore happened, so these steps come **before the site uses the restored database**:

1. Keep the site off the restored database (a restore on Render makes a new one, and the site keeps its old address until it is changed).
2. If the old database can still be read, save what was closed since. On the old one:

   ```
   psql "<old database>" -At -F ' ' -o closed.txt -c "SELECT user_id, position, attempt, status FROM guestbook_signature WHERE status NOT IN ('pending', 'approved')"
   ```

3. Against the restored one: `python manage.py recover_guestbook --closed closed.txt`. Without the old database, leave `--closed` out. It switches both off, makes every earlier preview and agreement void, erases what the list says was closed, and hides the rest. It says how many, and names any account that could sign again although it was taken down: restrict those on their staff pages.
4. Accounts deleted since the backup are back as well. Delete those again (the same comparison, on `users_customuser`). Their signatures go with them. Reports dealt with since are open again, with what they said: deal with them once more.
5. Delete `closed.txt`. Open the site. Check that an entry shows no signatures, that **Hidden** in the list holds the number the command gave, and that both switches are off.
6. Switch on when ready. Each writer finds their signature with **Look at it again**: same words, name and date. Once they agree it waits for review like a new one.

Redis does not need to be cleared: nothing here trusts it. Running the command again does no harm, except that whoever agreed in between has to agree again. **Use `--closed` only before the site is open again:** after that it can erase a new signature in the place of an old one.

**Could the site notice a restore by itself?** Partly, and it is not built. A restore on Render comes up as a new database with another address, so the address saved beside the switches could be compared with the one in use. But a restore into the same address is missed, and moving the database for other reasons hides every signature. It could only ever be a second net under the steps above.

### If an earlier draft was ever installed

Drafts of this app had migrations `0001_initial`, `0002_watch_identity` and `0003_erase_with_account`. They were never released. To know for certain, run `python manage.py showmigrations guestbook` on each lasting database **before the first deploy**: it must list nothing as applied except, later, `0001_time_capsule`.

If a draft was installed, the new migration stops with "An earlier draft of the guestbook is installed here" and changes nothing. Go back to the draft's own code, run `python manage.py migrate guestbook zero`, return to the new code, and run `migrate`. The first step deletes the draft's signatures: look at them first.

## Retention

| What | Kept |
|------|------|
| A preview's words | Never stored. The sealed copy in the page works for six hours |
| Which preview is the newest (`OpenPreview`: account, entry, a random code) | Until it is signed or changed, a recovery, or the account is deleted |
| Waiting and approved signatures | Until withdrawn, declined, taken down, or the account is deleted |
| The words, PSN ID and signing time of a closed one | Erased at once |
| The record of a closed one: entry, question, consent wording, outcome and when, account | Until the account is deleted. It decides whether they can answer again, and shows them what happened |
| What a reporter wrote | Until the report is dealt with, the signature is closed, or either account is deleted |
| The rest of a report: who, reason, times | Until the signature is closed, or either account is deleted. It stops a second report from the same member |

Database backups keep what they held until they are replaced. How long that is depends on the hosting plan: confirm it there, and never write a period into the policy that has not been confirmed.

## Search engines

Every guestbook page, and every part htmx loads, answers with `X-Robots-Tag: noindex`, and the section under a chapter is marked `data-nosnippet`. The campaign's own pages stay listed.

**What that cannot promise.** A search engine that runs the page's script and scrolls could still read approved answers as part of the chapter's page, and count them towards it. `data-nosnippet` keeps them out of Google's result text, not out of its index, and other engines may ignore it. Blocking the address in `robots.txt` would stop the loading, but then no engine could see the `noindex` either, and an address linked from elsewhere could be listed. So it is not blocked.

## Gotchas and Pitfalls

- **Renaming is only seen at the next sync.** Until then the old PSN ID is the one the site knows, and the one that is signed.
- **Never write a signature row outside `services.py`.** It holds the account's row against deletion, and uses the preview up.
- **Hold the account with `FOR KEY SHARE`, never Django's `select_for_update`.** Anything stronger makes signing in and payments wait.
- **Lock in this order:** the account, the preview, the signature, its reports. The switches come before signatures in `recover_guestbook`.
- **Two members who reported each other, deleting both accounts at the same instant,** can each hold what the other needs. The database stops one, whole, and it works the next time.
- **The migration takes a short lock on the accounts table.** It gives up after five seconds. If it fails on deploy, nothing has changed: run the deploy again.
- **Ask from other pages only through `rules.briefly`.** A plain query there takes the page down with the guestbook.
- **The links to accounts are not Django's.** The fields say `DO_NOTHING` and `db_constraint=False`, and migration 0001 adds the real ones. A new table that holds anything of a member needs its own.
- **The guestbook sits inside the Journey's htmx stage.** `_place.html` sets the target, swap and address bar again. Without that, a press in the guestbook is taken for a new chapter.
- **The text box has no `maxlength`, on purpose.** Browsers cut a long paste without saying so.
- **Changing what the preview promises?** Raise `services.CONSENT_VERSION`. Previews already open expire, and each row keeps the version it agreed to.
- **The pages are `private, no-store`.** A kept copy would outlive a withdrawal.

## Related Docs

- [Anniversary Hub](anniversary.md): release rules and the finale's day
- [Management Commands](../guides/management-commands.md): `recover_guestbook`
- [Sync Architecture](../architecture/sync-architecture.md): where a PSN ID and its privacy come from
