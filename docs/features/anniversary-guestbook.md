# Anniversary Guestbook

Under each released chapter of the [Anniversary Hub](anniversary.md), a linked member can leave one short answer to that entry's question. The founder reads every answer before it is public. There is no editing, replying, voting or sharing, and signing has nothing to do with unlocking trophies.

> **This repository is public and the campaign is a surprise until each release.** Never commit campaign questions or members' answers. Tests use the placeholders in `tests/guestbook_helpers.py`.

Both switches start off. With them off the Journey is the page it was before, for one extra small query on each chapter that has a question.

## Architecture Overview

**The guestbook asks the anniversary what is released.** `rules.find` calls `Campaign.released`, the Journey's own rule, on every read and every press. So an entry can be signed from the second it opens, earlier entries can be caught up at any time, the last two open together and are signed apart, and taking an entry down closes its guestbook at once. The team preview is never consulted. Locked, unfinished, without a question and never real all give the same 404.

**An entry without a question has no guestbook.** Leaving **Discussion prompt** blank is how to leave one out.

**The words never change.** A `Signature` row holds the text, the PSN ID and the question exactly as the member saw them in the preview. Agreeing again under a new PSN ID sends it back to review as another `version`, so a page the founder opened earlier cannot approve a name they have not seen.

**An agreement is good once, for what was on the screen.** The preview comes back sealed (`django.core.signing`) with the try it is for and the identity it was made under. Only a member's newest preview of an entry counts (its serial is kept in the cache, never its words). So a late or repeated press cannot undo a withdrawal, use up the second try, or sign after a change of name, link or privacy, even one that was undone.

**PSN's own account number decides who somebody is.** A PSN ID can be given up and taken by somebody else, so every signature keeps the account number it was signed with. Every read checks that number, the account here, the PSN ID, the link and the public history (`under_their_name`). If the number is another one the signature is hidden, and the member cannot agree again until the original PSN account is linked.

**The database counts every change of identity.** A read cannot know that something changed and changed back. A trigger on `trophies_profile` adds one to `IdentityVersion` whenever the PSN account, PSN ID, link or privacy of a linked profile really changes, in the same transaction. A signature shows only under the version it was agreed to. Because it is the database and not our code:

| Case | What happens |
|------|--------------|
| An ordinary sync, which writes the same values back | The trigger does not run |
| The count cannot be saved | The change is not saved either, so there is never one nobody recorded |
| A bulk update, or older code after a rollback | Counted all the same |
| The database itself is restored from a backup | Nobody can know. `recover_guestbook --hold` hides everything until its writer agrees again |

**Closed means erased.** Declining, withdrawing and taking down wipe the answer, the PSN ID, the PSN account number, the link to the profile and everything reporters wrote, in the same write. A database constraint refuses a closed row that still has its own. No copy is kept, of abusive answers included. What stays is the entry, the question, the outcome, the times and the account, which is what counts a member's tries.

**A decision is about what the founder read.** Each row on the list sends back the version it showed and its newest report on the page. Anything that changed since is left alone, and a later report stays open. There is no "select all", on one page or across them.

**No database link to accounts or profiles**, so older code can still delete an account after a rollback. A second trigger, on `users_customuser`, erases the member's signatures and unsigns their reports in the same transaction. If it fails, the account is not deleted and can be tried again.

## File Map

| File | Purpose |
|------|---------|
| `guestbook/models.py` | The switches, signatures and reports, and what counts as public |
| `guestbook/rules.py` | Which entries have a guestbook, whether it is open, when it closes |
| `guestbook/services.py` | Preview, sign, agree again, withdraw, approve, decline, take down, report |
| `guestbook/text.py` | What an answer may contain, and how it is counted |
| `guestbook/migrations/0002`, `0003` | The two triggers: count identity changes, erase with the account |
| `guestbook/watch.py` | Are both triggers there? |
| `recover_guestbook` | Makes it safe to switch on again after a rollback or a restored backup |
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

1. The member writes up to 160 characters of plain text and presses **Preview**. Nothing is stored.
2. The preview shows the answer and PSN ID exactly as they would appear, and says that it becomes public and stays in the archive.
3. They tick the box and press **Sign**. If their PSN ID or the question changed in between, they see a fresh preview first.
4. It waits for review. Only they and the founder can see it.

Who can sign: a signed-in member with a linked PSN profile that has synced, a public trophy history, and no `all_ugc` restriction.

| After | The member can |
|-------|----------------|
| Signing | Withdraw |
| A decline, or withdrawing | Sign that entry once more while signing is open |
| A second decline or withdrawal | Nothing more on that entry |
| A take-down | Nothing more on that entry |
| A change of PSN ID, link or privacy | Agree again, even after closing. Same name: it returns as it was. New name: it waits for review |
| Linking a different PSN account | Link the original one and agree again, or withdraw |
| Being held after a restored backup | Agree again. It waits for review |
| A change of the question | Withdraw, then use the one more try for the new question |

### Switching on

Django admin, **Guestbook switches** (site owner only). Add the row once, then:

| Switch | On | Off |
|--------|----|----|
| **Accepting signatures** | Members can sign released entries | Nobody can sign. Withdrawing and reporting still work |
| **Showing signatures** | Approved ones are public | None are public. Approvals are kept |

**Signing closes by itself** seven full days, at the same time of day in US Eastern, after the later of two moments: when the last two trophies really opened, and when **Accepting** was first switched on. A pause does not add time. Once the last two have had their day, taking an entry down does not open it again. The switches page shows the time.

**Neither switch turns on** unless both triggers are there.

**Signing first opened** is set by the first save with **Accepting** on, a test included. It matters only if signing first opens after the last two trophies.

### The questions are settled once signing opens

After **Accepting** has been on once, the campaign's form refuses a changed **Discussion prompt** and says how many answers it would hide. Ticking **Change the question** saves it all the same. The old answers are hidden, and come back if the old words are put back exactly.

### Reviewing

The founder reads the list twice a day while signing is open, at about 10 AM and 7 PM Eastern. If it cannot be read, switch **Accepting** off until it can. Nothing tells the founder about a new answer or report, and nothing tells a member about a decision: they see it on the entry and on **Your signatures**.

Django admin, **Signatures**. The list opens on what is waiting, longest wait first. **Public now** is exactly what anyone can read at that moment, switches and release included.

| Action | Does |
|--------|------|
| **Approve** | Makes it public while **Showing** is on. Refused if the member withdrew, their PSN ID or privacy changed, or the question changed |
| **Decline and erase** | For one still waiting. Asks first |
| **Take down and erase** | For one already approved. Asks first. Erases its reports' words too, and closes them, any that came in meanwhile included: what they were about is gone |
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

**After older code has run.** It does not know about signatures: they are not shown, and members cannot withdraw (erase by hand on request). The triggers stay in the database and keep working, so changes are still counted and a deleted account still erases its signatures. When the guestbook is back, before switching on:

1. Run `python manage.py recover_guestbook`. It switches both off, erases anything a deleted account left, and checks the triggers.
2. Read what it says. If the database was not keeping watch, it has held every signature and says how to put the triggers back.
3. Switch on.

**After the database is restored from a backup.** The backup can hold words that were since erased, and switches that were on. Before the site uses the restored database:

1. Run `python manage.py recover_guestbook --hold` on it. Both switches go off and every signature is hidden until its writer agrees to it again. Then it goes back to review.
2. Erase again, on request, what a member withdrew after the backup was made. Nothing can tell which those are, but none of them is shown.
3. Switch on.

## Retention

| What | Kept |
|------|------|
| A preview | Never stored. The sealed copy in the page works for six hours |
| Waiting and approved signatures | Until withdrawn, declined, taken down, or the account is deleted |
| The words and PSN ID of a closed one | Erased at once |
| The record of a closed one: entry, question, outcome, times, account | Until the account is deleted. It decides whether they can answer again, and shows them what happened |
| What a reporter wrote | Until the report is dealt with or the signature is closed |
| Who reported | Until the signature is closed, or the reporter's account goes. It stops a second report from the same member |
| A report's reason and times | Until the signature is erased with its account |
| `IdentityVersion` | A count for each profile that changed while linked. Holds nothing about the member |

Database backups keep what they held until they are replaced. How long that is depends on the hosting plan: confirm it there, and never write a period into the policy that has not been confirmed.

## Gotchas and Pitfalls

- **Correcting a question hides every answer to it.** Even one letter: an answer is never shown under words it did not answer. Putting the old words back brings them back. Settle the questions before switching on.
- **Renaming is only seen at the next sync.** Until then the old PSN ID is the one the site knows.
- **Never write a signature row outside `services.py`.** It holds the member's profile row, which is what a sync, an unlink and an account deletion also write to.
- **Nothing can tell that a backup was restored.** The steps above are the only protection, so they come before the site uses it.
- **Lock in this order:** the account, the profile, the signature, its reports in the order of their numbers. The triggers do.
- **Migrations 0002 and 0003 each take a short lock on a busy table** to create a trigger. They give up after five seconds. If one fails on deploy, nothing has changed: run the deploy again.
- **Renaming one of the five identity columns on `Profile`, or either table, means replacing the trigger.** `tests/engine/test_guestbook_identity.py` fails until it is.
- **A sync can undo a link.** The profile step of a full sync saves the link it read at its start. A member who links in those seconds may have to link again, and then agree again.
- **Take the profile lock with `no_key=True`.** A plain lock would hold up every trophy the sync is saving for that hunter.
- **The guestbook sits inside the Journey's htmx stage.** `_place.html` sets the target, swap and address bar again. Without that, a press in the guestbook is taken for a new chapter.
- **The text box has no `maxlength`, on purpose.** Browsers cut a long paste without saying so.
- **Changing what the preview promises?** Raise `services.CONSENT_VERSION`. Previews already open expire, and each row keeps the version it agreed to.
- **The pages are `private, no-store`.** A kept copy would outlive a withdrawal.

## Related Docs

- [Anniversary Hub](anniversary.md): release rules and the finale's day
- [Management Commands](../guides/management-commands.md): `recover_guestbook`
