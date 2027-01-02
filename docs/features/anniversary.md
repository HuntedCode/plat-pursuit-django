# Anniversary Hub

A small commemorative site-within-the-site at `/anniversary/2027/`: an opening, seven chapters that unlock one at a time, and a Platinum that completes the set. It has two views of the same content: the **Journey** (one chapter's picture, the timeline, its words, on one continuous surface) and the **Trophy List** (the whole set, drawn like one of the site's trophy lists). The trophies belong to the community, not to accounts: nothing here is earned, tracked, awarded or stored per member. After the campaign the pages stay up as an archive.

> **This repository is public and the campaign is a surprise until each release.** Never commit campaign text, artwork, file names, dates or screenshots, here or in a commit message, a test, a fixture or a pull request. Tests use the placeholders in `tests/anniversary_campaign.py`.

## Architecture Overview

One table (`AnniversaryEntry`, nine rows at most) holds the whole campaign, and one module (`anniversary/campaign.py`) decides what is public. `Campaign` answers for the hub, the sitemap and the admin's checks; `invitation()` answers for the homepage card from the opening's row alone. Neither answer is cached.

**The clock is the only scheduler.** A trophy is public when `release_at <= now`, worked out on each request. There is no job, no deploy and no cache to time. Moving a release time moves the release, in either direction.

**A locked trophy is only a number, a grade and a date.** Templates receive `Slot(position, entry, at, grade)`, with `entry` set to `None` until release, so a page cannot leak what it was never given. `at` is when it opens, or `None` once that moment has passed without it: visitors then read "Coming soon", never a missed date.

**All eight grades are public from the opening**, on each locked trophy in both views and as totals for the full set. A chapter's grade comes from its own row and nowhere else. The seventh trophy is Gold and the Platinum is the Platinum; those two are the only grades fixed in code. The campaign cannot be switched on until all seven are entered. If one is lost afterwards, that trophy stays locked with no grade shown, the totals step aside and the last two stay shut: a grade is never guessed. The `Campaign` object, which holds every row, reaches a template only in the preview. An early link redirects to the hub, with the same answer whether the trophy is early, unfinished or missing.

**The last two trophies are one release.** The seventh trophy and the Platinum open together or not at all, so the set goes from six to eight and is never seen at seven. Both must be finished, and every earlier chapter must be finished and out. The Platinum has no release time of its own (a database constraint refuses one). The pair opens at the latest release time among the seven chapters, which is the seventh's unless an earlier one has been moved past it. The hub features the seventh chapter and its picture, with the Platinum beside it.

**The hub changes over by itself.** It opens on the Journey until one full day after the last two really open, at the same time of day in US Eastern, then on the Trophy List, provided all eight are out. Missing content keeps the Journey in front. Optional artwork (the cover, the link preview image) and the homepage card play no part, and every chapter keeps its address.

**When the last two really open is kept on the opening's row** (`finale_opens_at`, shown there as "Last two open"). Every save works it out ahead of time, so nothing has to run, and nobody has to visit, when it arrives.

| What happens | The full day in front |
|--------------|-----------------------|
| Everything is ready early | Starts at the scheduled time |
| Content, an earlier chapter or the switch is late | Starts when the last missing piece is saved |
| A release time is moved, to a later moment that has passed included | Moves with it |
| A visit, a preview or an unrelated edit | Changes nothing |
| The last two are withdrawn during their day | Starts afresh when they return |
| They are withdrawn after their day | Is not repeated: the hub goes back to the Trophy List as soon as all eight are out |

**A kept time is checked before it is used** (`Campaign.kept_finale`). Rows can change without it: in a campaign from before the column, or while older code runs after a rollback. If the rows could not have led to the time on the row, their schedule stands in, on the pages at once and on the row at the next save. So an unrelated save never starts the day again, and a day that was cut short is not counted as one that was had.

**Unfinished content stays locked.** A row can be saved half written. It is not released until every required field is filled, even after its time passes, and one error an hour is logged while that is the case.

## File Map

| File | Purpose |
|------|---------|
| `anniversary/models.py` | The table, what "finished" means (`missing()`), validation |
| `anniversary/campaign.py` | The release rules, the finale's day, the homepage card, the readiness report |
| `anniversary/images.py` | Checks and re-encodes every upload |
| `anniversary/views.py` | The hub, the opening, one page per trophy, the Trophy List |
| `anniversary/admin.py` | Content entry in US Eastern time, the two gap-filling buttons, the proof sheet |
| `templates/anniversary/` | The page (`hub.html`), the swapped display (`_stage.html`) and its two views, the homepage card, the preview bar |
| `templates/admin/anniversary/` | The list's shortcuts and the proof sheet |
| `static/css/components/anniversary.css`, `static/js/anniversary.js` | Styling; focus, the enlarged picture and failure handling |

## Key Flows

### A visit

| Address | Shows |
|---------|-------|
| `/anniversary/2027/` | The newest chapter, or the opening before there is one. The Trophy List once the campaign is an archive |
| `/anniversary/2027/opening/` | The opening, at any time after it is released |
| `/anniversary/2027/1/` to `/8/` | That trophy, or a redirect to the hub while it is locked |
| `/anniversary/2027/trophies/` | The Trophy List. `?chapter=3` (0 is the opening) keeps that chapter selected; one that is locked or not real is ignored without comment |
| Anything else below it, or any of these while the campaign is off | 404 |

On a phone (under 768 px) the first seven chapters read picture, trophy, words, Platinum invitation, timeline, Previous and Next. Wider, the timeline is straight under the picture. The page holds one timeline for each and shows only one, so the keyboard and a screen reader meet things in the order they are seen. The opening and the Platinum have one timeline, in one place, on every screen.

Every selection is an ordinary link. htmx upgrades it to swap `#anniversary-stage` and push the address; without JavaScript the same link loads the page. The picture is a link too: a script opens it over the page, and without one it opens the image itself.

### Entering content

Django admin, **Anniversary entries** (superusers only). All times there are US Eastern, and are kept to the minute: seconds are dropped, because no page shows them.

**An older page cannot undo a newer save.** If an entry was saved after you opened it, in another tab or by somebody else, saving or deleting from the older page is refused and nothing is written. What you typed stays on the screen: copy it, open the entry again and carry on. Saving one entry does not affect pages open on the others. Entries are deleted one at a time, from their own page.

| On the list page | Does |
|------------------|------|
| **Create all nine entries** | Adds a blank row for each position that has none |
| **Fill in release times** | Gives each chapter without a time one: the opening's time of day, one day apart. Refused while the campaign is on, because a time in the past would release a finished chapter at once, and when any of them would fall in an hour the clocks skip or repeat |
| **Proof sheet** | Every word, description, picture and time on one page |
| **Preview at** | The hub at the second each release happens, and at the second it becomes an archive. **Trophy 7** shows the last two together |

Both buttons only fill gaps: neither changes a value already entered, and neither can switch the campaign on.

| Position | Required before it can be released |
|----------|------------------------------------|
| Opening | Release time, picture and its description, heading, text |
| Trophy 1 to 7 | Release time, trophy name, grade (Gold for Trophy 7), description, artwork and its description, picture and its description, heading, text |
| Platinum | Trophy name, description, artwork and its description, a closing message. It has no heading or picture: its name and the seventh chapter's picture are used |

- **The Trophy List's title, introduction and cover** are on the opening row, optional, and public from the opening. A blank title or introduction shows standard wording. A cover needs a description. None of them can hold up a release.
- **Text is plain.** A blank line starts a new paragraph. HTML shows as typed.
- **Prompt and link are optional.** The prompt is also the question the [guestbook](anniversary-guestbook.md) asks, so once signing has opened, rewording it hides every answer to the old words and the form asks first. A link goes to a page on this site (`/badges/`) or an `https` address, and needs a label.
- **Focal point** (opening only) chooses the part of the opening's picture that stands in for a missing cover: 0 is left or top, 100 is right or bottom.
- **The homepage card** lives on the opening row and needs a title, a button label and an end time. It starts with the opening's release time.
- **The end time is a backstop.** If the last two open before it, the card stays for their full day and goes as the hub changes to the Trophy List, whatever the typed time. If they do not, it goes at the typed time and a later finale does not bring it back. Set it after the planned finale. Once the finale is open, bringing the end time forward no longer removes the card, unless it is set to before the finale opened: clear the title instead.
- **The list page reports** what is missing, any release times that are out of order, a Platinum that is holding the seventh trophy back, and a homepage card that would end before the last two open.

### Preparing artwork

| Artwork | Supply | Delivered |
|---------|--------|-----------|
| Chapter picture | 16:9, 1920 x 1080 or larger (1600 px wide is the least accepted), sRGB, JPEG, PNG or WebP | WebP, 1600 and 800 px |
| Trophy | Square, 1024 px (512 is the least accepted), sRGB, JPEG, PNG or WebP. Either a full picture that fills the square, or an object on a transparent background | WebP, 512 and 192 px |
| Cover (optional) | 3:4 portrait, 1200 x 1600 (900 px wide is the least accepted), sRGB, showing nothing from any chapter | WebP, 600 and 300 px |
| Social preview | 16:9, 1200 px wide or more (1600 x 900 is fine), showing nothing from any chapter | JPEG, 1200 x 675 |

Uploads are limited to 25 MB. Each is re-encoded, which drops location, camera, author and editing data, and is stored under a random name. The original file and its name are never stored.

- **Convert to sRGB first.** The colour profile is dropped with the other metadata, so a file in another colour space will shift.
- **Remove metadata and use a neutral file name anyway.** The upload still crosses the network and sits on the machine it came from.
- **Chapter pictures are shown whole.** Nothing is cropped, so the edges will be seen; only the very tips of the corners are rounded. A small enlarge mark sits in the bottom right corner. Enlarged, the picture opens whole, and **Zoom in** goes past its stored 1600 px on a large screen, where it softens slightly.
- **Trophy names are shown whole.** Avoid a single word longer than nine letters: on the narrowest phones it breaks in two.
- **Trophy artwork is read small.** 56 px in the list and on the timeline (72 px there on a desktop), 88 to 96 px beside its chapter, and up to 144 px for the Platinum. One clear subject reads better than a scene.
- **The site rounds trophy corners and adds the grade.** Every trophy sits in a softly rounded square, so supply square corners, keep the subject off them, and leave out frames, cups and grade colours. A transparent object stands on a plain dark square.
- **The opening's text is the welcome.** It follows the picture directly, before the trophies, and its first paragraph is set a little larger. Keep it short: on a phone the trophies start below it. **Skip to the trophies** in the heading is there for returning visitors.
- **Keep words out of pictures.** Screen readers and small phones cannot use them. A cover is about 104 px wide on a phone.

### Previewing

`?preview=anniversary` opens any of these pages, **for superusers only**, with everything released, whether or not the campaign is on. The site's other previews also open for staff and moderators; `previewing_campaign` keeps this one closed to them. Add `&at=YYYY-MM-DDTHH:MM` to stand at that Eastern time, with today's content: a finale that opened late stays locked until the moment it really opened (a time the clocks skip or repeat is ignored; the links on the list page carry their offset, so they always work). Links inside keep the preview. `/?preview=anniversary` shows the homepage card. The opening must be finished before the chapters can be previewed; until then the preview lists what is left. The same goes for the last two trophies: a preview shows what a visitor would get, so neither appears until both, and every chapter before them, are finished. Read their words on the proof sheet in the meantime.

### Turning it on, and off again

1. Deploy. The migrations create one empty table and nothing changes for visitors.
2. Enter the content, read the proof sheet, then check each **Preview at** link.
3. Tick **Campaign is on** on the opening row. It is refused while the opening is unfinished or any of the seven grades is missing. Nothing is public until the opening's release time.

| To undo | Do this | Effect |
|---------|---------|--------|
| One chapter | Move its release time later | It locks again at once, and so do the seventh trophy and the Platinum, until the new time |
| The homepage card | Clear its title | Gone from every homepage opened after the save; the hub stays |
| The whole campaign | Untick **Campaign is on** | Every page is a 404 and the card goes; content is kept and can be switched back on |
| The December 30 corrections alone | Revert them and leave migrations `0004` and `0005` in place: one column, its time, and some help text. The older code reads, saves and creates rows with them there. Do not reverse `0004`: that deletes the time the last two opened | The earlier behaviour returns, including a homepage card that can outlive its withdrawal by a minute. See **Putting the corrections back** |
| The code | Revert the merge and deploy | The pages, card and admin go. **Leave the table**: nothing reads it, nothing refers to it, and the content survives for a second try |
| The latest look alone | Revert it and leave migrations `0003` to `0005` in place: help text and one column | The earlier look returns. Pictures already saved still show, but the older code refuses to accept a new full-picture trophy |
| The Trophy List alone | Revert to the version before it and leave migrations `0002` to `0005` in place. The older code reads and saves existing rows, but cannot create one, so make sure all nine exist first. It also keeps the Platinum locked until it has a heading, which it asks for, its previews open for staff and moderators, and it can open the seventh trophy without the Platinum | The Journey carries on in its earlier layout |
| The table | Not part of a rollback. If it must go, revert the code first and drop the table in a later, separate change | Deletes the content. With the table gone while the code is live, the hub, the sitemap and the Django admin all fail |

### Putting the corrections back

1. Deploy them. The hub is right at once: it goes by the time on the opening's row if the rows still fit it, and by their schedule if not.
2. Open any entry and press **Save**, changing nothing. That puts the row's own time right, which the homepage card goes by. It does not start the finale's day.
3. Check **Last two open** on the opening's page.

| While the older code ran | After step 2 |
|--------------------------|--------------|
| Nothing that matters changed, even in the middle of the finale's day | The day carries on from when it began |
| A release time was put off | The finale's day runs from the new time |
| The last two were taken down during their day, and are still down | They get a fresh day when they return |
| They were taken down after their day | It is not repeated |
| They were finished late, taken down and put back, or brought forward to a time that has passed | The older code left no record of the moment. The schedule stands in, or the time already kept |
| The entry that holds them back, or was put off, was saved again more than a day after they were first due | That later save hides what happened. The day counts as had |

If the day is wrong after that and is not over yet, switch the campaign off and on again: it starts afresh. If it counts as had, only a new opening row gives it back, as after a rehearsal.

Migration `0005` does the same for a campaign that was already finished and switched on before it had the column: its schedule becomes the time kept.

## Integration Points

- [Guestbook](anniversary-guestbook.md): under each released entry that has a prompt, while its own switches are on. It reads this campaign and never writes to it
- [Home Page](home-page.md): the card sits below the hero in all four states
- [SEO](../reference/seo-meta-tags.md): the hub joins the sitemap when it opens. Every address shares the one neutral preview image
- [What's New](whats-new.md): `safe_site_path` there also checks this feature's links

## Gotchas and Pitfalls

- **Grade, selection and focus each have one look.** Grade is a small cup and the word in the trophy's metal, selected is a cyan ring or bar, keyboard focus is a white outline. Do not lend one's colour to another: the selected trophy often has focus as well, and both must show.
- **Saved pictures are reachable by address.** Media is served to anyone who has the exact URL. The name is 32 random characters and no public page prints it before release, so it cannot be guessed, but do not paste a preview image's address anywhere.
- **Replaced and cleared pictures stay in storage** under their old random names. If one must be gone, delete the file from the bucket.
- **An early release cannot be fully undone.** Moving the time back locks the page, but not the copies in people's browsers, screenshots or link previews.
- **The collection's title is public from the opening, whatever words it uses.** `test_a_title_that_repeats_a_locked_name_gives_away_nothing_else` holds the pages to that one exception.
- **Finishing one of the first six late? Move its release time too.** The time on the row is the date visitors see on it. The admin list says so while one is overdue. If it then says a later chapter that is already out is set to release no later than this one, that is expected: leave the later one alone, or it would lock again. The last two need nothing: they are dated by when they really opened, and get their full day from then, unless they have already had it.
- **A rehearsal uses the finale up.** If the campaign is switched on with everything finished and its times in the past, the last two open, and once a day has gone by they count as having had it. The list page says so. To give it back, delete the opening row and enter it again.
- **While the campaign is on, a trophy cannot be deleted**, because its grade is public. To take one down, move its release time later.
- **One unfinished chapter holds back the last two.** Once their time passes, visitors read "Coming soon" on both until everything is finished.
- **Nothing here may look earned.** Real trophy lists mark earned trophies with a green edge. These rows have no edge, keep the trophy's metal to its small cup and grade, and say "Unlocked together".
- **Change rows through the admin, or `save()`.** `QuerySet.update()` and `bulk_create()` skip the lock and leave `finale_opens_at` as it was until the next save. A script that calls `save()` on a copy it read earlier writes every field of that copy: the refusal of older pages is the admin's.
- **A page has two timelines on the first seven chapters.** Anything that counts or finds tiles must look at the visible one.
- **Do not cache the homepage card.** A request that read the row before a withdrawal and finished after it would put the card back, and a save that cannot reach the cache would leave it there. One small query on each homepage is the price (so if the database is unreachable the homepage waits for it to fail before showing without the card), and `tests/engine/test_landing.py` allows for exactly that one.
- **Never freeze time around Playwright.** freezegun stops the clock its event loop runs on, and it can leave REST framework's rate limiter holding a fake clock for later tests. These tests patch `timezone.now` instead.
- **The pages are `private, no-store`.** An edge or browser copy would outlive a release. Do not add a cache rule for them.

## Cache Keys

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `anniversary:overdue:{position}` | 1h | Limits the "due but unfinished" error to one an hour |

## Related Docs

- [Page Principles](../design/page-principles.md): why the card sits below each page's job
- [Testing](../guides/testing.md): running the browser tests
