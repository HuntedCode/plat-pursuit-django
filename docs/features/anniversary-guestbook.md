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

**The database erases with the account.** Signatures, previews and reports hang on the account by the database's own `ON DELETE CASCADE`, so older code after a rollback erases them too. If it fails, the whole deletion is undone. What the member is then told is under [When deleting an account goes wrong](#when-deleting-an-account-goes-wrong).

**An agreement holds until the next recovery.** Each run of `recover_guestbook` makes a random mark. Every signature carries the mark it was agreed to under, and with any other mark it is hidden on every page, whatever its dates, status and the switches say. Agreeing again gives it the new mark and sends it back to review. It is a mark and not a time because a server's clock can be wrong, and a second restore can bring back an earlier recovery. See [Restoring the database](#restoring-the-database).

**A press is about what was on its page.** The pages that withdraw and report send back a one-way code of everything they showed, with the last recovery in it. It is compared again once nobody else can touch the row. Anything else, such as an open page from before a recovery, changes nothing and shows what is there now. The number in the address is not enough: a restored database gives the same numbers out again. An approval in between does not stop a withdrawal.

**A decision is about what the founder read.** Each row on the list sends back the version it showed and its newest report on the page. Anything that changed since is left alone, and a later report stays open. There is no "select all", on one page or across them.

**No other page needs it.** The Journey, Settings and the campaign's admin ask through `rules.briefly`, which waits for a lock for half a second at most. If the tables are missing, locked or failing, the chapter shows without a guestbook, Settings without its row, and the campaign's form saves everything but a changed question.

## File Map

| File | Purpose |
|------|---------|
| `guestbook/models.py` | The switches, signatures and reports, and what counts as public |
| `guestbook/rules.py` | Which entries have a guestbook, whether it is open, when it closes |
| `guestbook/services.py` | Preview, sign, agree again, withdraw, approve, decline, take down, report |
| `guestbook/text.py` | What an answer may contain, and how it is counted |
| `guestbook/migrations/0001_guestbook.py` | Every table, and the links that erase with the account. All or nothing |
| `guestbook/preflight.py`, `check_guestbook` | Whether a database is ready, before and after the migration. Only looks |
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

Django admin, **Guestbook switches** (site owner only). Neither can be switched on while `check_guestbook after` would find anything wrong: the form says what. Switching one or both off always works. Add the row once, then:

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

### When deleting an account goes wrong

The guestbook erases with the account, so this is part of its promise. It works the same with both switches off. An error alone does not say whether the account is gone: the connection can be lost after the database has finished. So the database is asked (`SettingsView._delete_account`).

| The account | The member | The log, always with the account's number, never with what it wrote |
|-------------|------------|--------------------------------------------------------------------|
| Still there | Stays signed in. "Nothing has been deleted", and can try again | `Account deletion FAILED and was undone` |
| Gone, and something after it failed | Sees the goodbye page and is signed out. Nothing suggests trying again | `Account deletion DONE, but ...` |
| Nobody can tell | Is told that, and how to find out: still signed in means it was not deleted | `Account deletion UNCERTAIN` |

If the session cannot be ended, the browser is told to forget it. What may stay in the sessions table names an account that does not exist, and signs nobody in.

After `UNCERTAIN`, look for the account's number in the admin and answer the member if they write.

### Before the first deploy

`showmigrations` is not enough. It lists what the code knows, so it says nothing of an earlier draft's records, and nothing of tables, functions or triggers that are there without one. Two checks look at the records and the objects themselves. Both only read, and both stop on anything they do not recognise.

**1. Before merging**, on every lasting database (the live one, and any staging copy). The command below is not deployed yet, so ask the database itself, in `python manage.py dbshell`. Both answers must be **0 rows**:

```sql
-- what is installed
SELECT app, name, applied FROM django_migrations WHERE app = 'guestbook';
SELECT 'table, index or sequence' AS kind, oid::regclass::text AS name FROM pg_class WHERE relname LIKE 'guestbook%'
UNION ALL SELECT 'function', oid::regprocedure::text FROM pg_proc WHERE proname LIKE 'guestbook%'
UNION ALL SELECT 'trigger', tgname || ' on ' || tgrelid::regclass::text FROM pg_trigger WHERE tgname LIKE 'guestbook%';
```

Any row: stop, and see [If an earlier draft was ever installed](#if-an-earlier-draft-was-ever-installed). The migration refuses such a database by itself as well, and changes nothing.

**2. After `migrate`, before the site serves the new version:**

```
python manage.py check_guestbook after
```

It passes only if there is exactly one record, `0001_guestbook`, with exactly its tables and columns, its rules by name and no others, no trigger or function of an earlier draft, and the four links that erase with the account: defined as they should be, checked against the rows, and switched on. Otherwise it says what is wrong and ends with an error, so `migrate && check_guestbook after` stops a deploy. If the deploy cannot be stopped there, leave both switches off until it says READY. They refuse to go on without it.

`python manage.py check_guestbook before` does the first check once the code is there. It also passes on a database where the guestbook is already whole, for a second deploy after a rollback.

### Turning it off, and rolling back

| To undo | Do this |
|---------|---------|
| One signature | Take it down |
| Everything public, now | Switch **Showing** off |
| New signatures, now | Switch **Accepting** off |
| The code | Switch both off. Wait a minute, so that presses on their way in are done. Then revert and deploy. **Leave the tables in place** |

**Switching off is the better way back.** Members can still see and withdraw what they signed, signed in as themselves. Revert the code only if the code itself is the trouble.

**While older code runs** nothing is shown or taken, a page that was left open gets "not found" and stores nothing, and members have no page to withdraw on. Two ways are left:

- **Deleting the account** erases everything, under any version of the code. The member does it signed in, on Settings.
- **By hand, on request.** The privacy policy still promises it, so do it as soon as it is asked. An email address can be faked, so make sure first: answer to the address **on the account**, never to another one, and go on only when a reply comes back from there. Ask which entry. Then, in `python manage.py dbshell`:

```sql
BEGIN;
DELETE FROM guestbook_signaturereport WHERE signature_id IN (SELECT id FROM guestbook_signature WHERE user_id = <account> AND position = <entry>);
UPDATE guestbook_signature SET status = 'withdrawn', text = '', shown_as = '', signed_on = NULL, consented_at = NULL,
       decided_at = now()
 WHERE user_id = <account> AND position = <entry> AND status IN ('pending', 'approved');
COMMIT;
```

The `UPDATE` must say 1. Anything else: type `ROLLBACK;` in place of `COMMIT;` and look again.

Older code also lets an answered question be changed. Its answers are then hidden, and that entry cannot be signed, until the old words are put back. So when the guestbook is deployed again, run `check_guestbook before`, look at **Hidden** in the list and put back any question it shows. Then switch it on.

### Restoring the database

A backup can hold words that were since erased, previews that were since used, sessions that were since ended, and switches that were on. Nothing can tell that a restore happened, so these steps come **before the site uses the restored database**:

1. **Stop the site**, and everything else that writes: a withdrawal made on the old database after step 2 would be lost. Keep the site off the restored one (a restore on Render makes a new one, and the site keeps its old address until it is changed).
2. If the old database can still be read, save what was closed since. On the old one:

   ```
   psql "<old database>" -At -F ' ' -o closed.txt -c "SELECT user_id, position, attempt, status FROM guestbook_signature WHERE status NOT IN ('pending', 'approved')"
   ```

3. Against the restored one: `python manage.py check_guestbook after`. A restore can leave the links that erase with the account switched off, and this finds it. Go on only when it says READY. If the backup is from before the guestbook was installed, run `check_guestbook before` and `migrate` first.
4. `python manage.py recover_guestbook --closed closed.txt`. Without the old database, leave `--closed` out. It switches both off, makes every earlier preview, agreement and open page void, erases what the list says was closed, hides the rest, and signs **everybody** out of the site. It then asks the rule that shows signatures how many would be public with **Showing** on, and undoes itself unless the answer is 0. It also names any account that could sign again although it was taken down: restrict those on their staff pages.
5. Accounts deleted since the backup are back as well. Delete those again (the same comparison, on `users_customuser`). Their signatures go with them. Reports dealt with since are open again, with what they said: deal with them once more.
6. Delete `closed.txt`. Run `check_guestbook after` once more: it must say READY, both switches off, and **Would be public with Showing on: 0**. Open the site, and check that an entry shows no signatures and that **Hidden** in the list holds as many as **Signatures waiting or approved** in that last check. That can be fewer than step 4 said, because step 5 erased some.
7. Switch on when ready. Each writer finds their signature with **Look at it again**: same words, name and date. Once they agree it waits for review like a new one. A member who is barred from posting cannot, and theirs stays hidden.

Redis does not need to be cleared: nothing here trusts it. Running the command again does no harm, except that whoever agreed in between has to agree again, and everybody has to sign in again. **Use `--closed` only before the site is open again:** after that it can erase a new signature in the place of an old one. After every later restore, run it again.

A browser that kept a page from before cannot do anything with it. Its press leads to signing in, and then to what is there now.

**Could the site notice a restore by itself?** Partly, and it is not built. A restore on Render comes up as a new database with another address, so the address saved beside the switches could be compared with the one in use. But a restore into the same address is missed, and moving the database for other reasons hides every signature. It could only ever be a second net under the steps above.

### If an earlier draft was ever installed

Drafts of this app had migrations `0001_initial`, `0002_watch_identity`, `0003_erase_with_account` and, later, `0001_time_capsule`. They were never released. [Before the first deploy](#before-the-first-deploy) says how to know for certain. `0001_guestbook` is the only one that belongs.

If one was installed, the new migration stops with "An earlier draft of the guestbook is installed here" and changes nothing. Go back to the draft's own code, run `python manage.py migrate guestbook zero`, return to the new code, and look again: both answers must be 0 rows. The first step deletes the draft's signatures: look at them first. If something is still left, such as a record without tables, find out where it came from before removing it by hand.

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
- **Changing what a page that withdraws or reports says?** Anything in it that can change meanwhile belongs in `services.to_withdraw` or `to_report`, as the closed deadline does.
- **Changing the migration, a table or a link?** `guestbook/preflight.py` has to say the same. Its tests break each one on purpose.
- **Changing what the preview promises?** Raise `services.CONSENT_VERSION`. Previews already open expire, and each row keeps the version it agreed to.
- **The pages are `private, no-store`.** A kept copy would outlive a withdrawal.

## Related Docs

- [Anniversary Hub](anniversary.md): release rules and the finale's day
- [Management Commands](../guides/management-commands.md): `check_guestbook`, `recover_guestbook`
- [Sync Architecture](../architecture/sync-architecture.md): where a PSN ID and its privacy come from
