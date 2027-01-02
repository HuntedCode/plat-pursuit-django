# Anniversary Guestbook

Under each released chapter of the [Anniversary Hub](anniversary.md), a linked member can leave one short answer to that entry's question. The founder reads every answer before it is public. There is no editing, replying, voting or sharing, and signing has nothing to do with unlocking trophies.

> **This repository is public and the campaign is a surprise until each release.** Never commit campaign questions or members' answers. Tests use the placeholders in `tests/guestbook_helpers.py`.

Both switches start off. With them off the Journey is the page it was before, for one extra small query on each chapter that has a question.

## Architecture Overview

**The guestbook asks the anniversary what is released.** `rules.find` calls `Campaign.released`, the Journey's own rule, on every read and every press. So an entry can be signed from the second it opens, earlier entries can be caught up at any time, the last two open together and are signed apart, and taking an entry down closes its guestbook at once. The team preview is never consulted. Locked, unfinished, without a question and never real all give the same 404.

**An entry without a question has no guestbook.** Leaving **Discussion prompt** blank is how to leave one out.

**What was agreed to never changes in place.** A `Signature` row holds the text, the PSN ID and the question exactly as the member saw them in the preview. The preview comes back sealed (`django.core.signing`), so what is signed is what was shown. A new PSN ID makes a new row that waits for review, so a page the founder opened earlier cannot approve a name they have not seen.

**Two checks guard the name.** Every read checks that the signature still belongs to the same account, PSN profile and PSN ID, with a public history (`under_their_name`). A signal also marks the signature at the moment any of those change (`lapsed_at`), because a read cannot know that something changed and changed back. The signal judges by the database, not by the profile being saved: sync jobs save one field from copies they may have read before the member linked.

**Closed means erased.** Declining, withdrawing and taking down wipe the answer and the PSN ID in the same write, and a database constraint refuses a closed row that still has them. What stays is the entry, the question, the outcome, the times and the account, which is what counts a member's tries.

**No database link to accounts or profiles.** Creating the tables takes no lock on either, and older code can still delete an account after a rollback. `guestbook/signals.py` erases signatures when an account goes.

## File Map

| File | Purpose |
|------|---------|
| `guestbook/models.py` | The switches, signatures and reports, and what counts as public |
| `guestbook/rules.py` | Which entries have a guestbook, whether it is open, when it closes |
| `guestbook/services.py` | Preview, sign, agree again, withdraw, approve, decline, take down, report |
| `guestbook/text.py` | What an answer may contain, and how it is counted |
| `guestbook/signals.py` | Hides after an identity change, erases with the account |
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

Who can sign: a signed-in member with a linked PSN profile, a public trophy history, and no `all_ugc` restriction.

| After | The member can |
|-------|----------------|
| Signing | Withdraw |
| A decline, or withdrawing | Sign that entry once more while signing is open |
| A second decline or withdrawal | Nothing more on that entry |
| A take-down | Nothing more on that entry |
| A change of PSN ID, link or privacy | Agree again, even after closing. Same name: it returns as it was. New name: it waits for review |
| A change of the question | Withdraw, then use the one more try for the new question |

### Switching on

Django admin, **Guestbook switches** (site owner only). Add the row once, then:

| Switch | On | Off |
|--------|----|----|
| **Accepting signatures** | Members can sign released entries | Nobody can sign. Withdrawing and reporting still work |
| **Showing signatures** | Approved ones are public | None are public. Approvals are kept |

**Signing closes by itself** seven full days, at the same time of day in US Eastern, after the later of two moments: when the last two trophies really opened, and when **Accepting** was first switched on. A pause does not add time. Once the last two have had their day, taking an entry down does not open it again. The switches page shows the time.

**Signing first opened** is set by the first save with **Accepting** on, a test included. It matters only if signing first opens after the last two trophies.

### Reviewing

Django admin, **Signatures**. The list opens on what is waiting, longest wait first.

| Action | Does |
|--------|------|
| **Approve** | Makes it public while **Showing** is on. Refused if the member withdrew, their PSN ID or privacy changed, or the question changed |
| **Decline and erase** | For one still waiting. Asks first |
| **Take down and erase** | For one already approved. Asks first, and closes its reports |
| **Keep, and mark reports as dealt with** | Leaves it up |

Nothing in the list can be edited, added or deleted. Reports never hide anything by themselves. The admin's history keeps who decided and when, never the words.

To stop one member from signing at all, apply the **All user-submitted content** restriction on their staff page. It hides nothing already published.

### Turning it off, and rolling back

| To undo | Do this |
|---------|---------|
| One signature | Take it down |
| Everything public, now | Switch **Showing** off |
| New signatures, now | Switch **Accepting** off |
| The code | Switch both off, then revert and deploy. **Leave the tables in place** |

Older code does not know about signatures. While it runs they are not shown, members cannot withdraw (erase by hand on request), and a deleted account leaves its signatures behind. When the guestbook is back:

1. Leave both switches off. Run `python manage.py erase_orphaned_signatures`.
2. A PSN ID, link or privacy that changed and changed back meanwhile was not marked, so that signature shows again without being agreed to again. One that is still different stays hidden.
3. Switch on.

## Retention

| What | Kept |
|------|------|
| A preview | Never stored. The sealed copy in the page works for six hours |
| Waiting and approved signatures | Until withdrawn, declined, taken down, or the account is deleted |
| The words and PSN ID of a closed one | Erased at once |
| The record of a closed one | Until the account is deleted |
| Reports | Until the signature is erased with its account. If the reporter's account goes, their name and words go and the reason stays |

Database backups keep what they held until they expire.

## Gotchas and Pitfalls

- **Correcting a question hides every answer to it.** Even one letter: an answer is never shown under words it did not answer. Putting the old words back brings them back. Settle the questions before switching on.
- **Renaming is only seen at the next sync.** Until then the old PSN ID is the one the site knows.
- **Never write a signature row outside `services.py`.** It holds the member's profile row, which is what a sync, an unlink and an account deletion also write to.
- **`Profile.objects.update()` sends no signal.** The read-time check still hides what does not match, but a change that is undone the same way is not remembered. Save identity fields with `save()`.
- **Take the profile lock with `no_key=True`.** A plain lock would hold up every trophy the sync is saving for that hunter.
- **The guestbook sits inside the Journey's htmx stage.** `_place.html` sets the target, swap and address bar again. Without that, a press in the guestbook is taken for a new chapter.
- **The text box has no `maxlength`, on purpose.** Browsers cut a long paste without saying so.
- **Changing what the preview promises?** Raise `services.CONSENT_VERSION`. Previews already open expire, and each row keeps the version it agreed to.
- **The pages are `private, no-store`.** A kept copy would outlive a withdrawal.

## Related Docs

- [Anniversary Hub](anniversary.md): release rules and the finale's day
- [Management Commands](../guides/management-commands.md): `erase_orphaned_signatures`
