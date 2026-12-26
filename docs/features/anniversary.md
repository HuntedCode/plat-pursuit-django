# Anniversary Hub

A small commemorative site-within-the-site at `/anniversary/2027/`: an opening, seven chapters that unlock one at a time, and a Platinum that completes the set. It has two views of the same content: the **Journey** (one chapter's picture, the timeline, its words) and the **Trophy List** (the whole set, drawn like one of the site's trophy lists). The trophies belong to the community, not to accounts: nothing here is earned, tracked, awarded or stored per member. After the campaign the pages stay up as an archive.

> **This repository is public and the campaign is a surprise until each release.** Never commit campaign text, artwork, file names, dates or screenshots, here or in a commit message, a test, a fixture or a pull request. Tests use the placeholders in `tests/anniversary_campaign.py`.

## Architecture Overview

One table (`AnniversaryEntry`, nine rows at most) holds the whole campaign, and one module (`anniversary/campaign.py`) decides what is public. `Campaign` answers for the hub, the sitemap and the admin's checks; `invitation()` answers for the homepage card from a small cached copy.

**The clock is the only scheduler.** A trophy is public when `release_at <= now`, worked out on each request. There is no job, no deploy and no cache to time. Moving a release time moves the release, in either direction.

**A locked trophy is only a number and a date.** Templates receive `Slot(position, entry, at)`, with `entry` set to `None` until release, so a page cannot leak what it was never given. `at` is when it opens, or `None` once that moment has passed without it: visitors then read "Coming soon", never a missed date. The set's grade totals are public from the opening, as counts; which locked chapter has which grade is not. The `Campaign` object, which holds every row, reaches a template only in the preview. An early link redirects to the hub, with the same answer whether the trophy is early, unfinished or missing.

**The Platinum has no release time.** It unlocks with the seventh trophy, once all seven are out. A database constraint refuses a time on it.

**The hub changes over by itself.** It opens on the Journey until midnight Eastern after the final chapter's day, then on the Trophy List, provided all eight are out. A chapter that is running late keeps the Journey in front. Nothing is set or scheduled for this, and every chapter keeps its address.

**Unfinished content stays locked.** A row can be saved half written. It is not released until every required field is filled, even after its time passes, and one error an hour is logged while that is the case.

## File Map

| File | Purpose |
|------|---------|
| `anniversary/models.py` | The table, what "finished" means (`missing()`), validation |
| `anniversary/campaign.py` | The release rules, the homepage card, the readiness report |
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

Every selection is an ordinary link. htmx upgrades it to swap `#anniversary-stage` and push the address; without JavaScript the same link loads the page. The picture is a link too: a script opens it over the page, and without one it opens the image itself.

### Entering content

Django admin, **Anniversary entries** (superusers only). All times there are US Eastern.

| On the list page | Does |
|------------------|------|
| **Create all nine entries** | Adds a blank row for each position that has none |
| **Fill in release times** | Gives each chapter without a time one: the opening's time of day, one day apart. Refused while the campaign is on, because a time in the past would release a finished chapter at once |
| **Proof sheet** | Every word, description, picture and time on one page |
| **Preview at** | The hub at the second each release happens, and as an archive |

Both buttons only fill gaps: neither changes a value already entered, and neither can switch the campaign on.

| Position | Required before it can be released |
|----------|------------------------------------|
| Opening | Release time, picture and its description, heading, text |
| Trophy 1 to 7 | Release time, trophy name, grade, description, artwork and its description, picture and its description, heading, text |
| Platinum | Trophy name, description, artwork and its description, a closing message. It has no heading or picture: its name and the seventh chapter's picture are used |

- **The Trophy List's title, introduction and cover** are on the opening row, optional, and public from the opening. A blank title or introduction shows standard wording. A cover needs a description. None of them can hold up a release.
- **Text is plain.** A blank line starts a new paragraph. HTML shows as typed.
- **Prompt and link are optional.** A link goes to a page on this site (`/badges/`) or an `https` address, and needs a label.
- **Focal point** (opening only) chooses the part of the opening's picture that stands in for a missing cover: 0 is left or top, 100 is right or bottom.
- **The homepage card** lives on the opening row and needs a title, a button label and an end time. It starts with the opening's release time.
- **The list page reports** what is missing, and any release times that are out of order.

### Preparing artwork

| Artwork | Supply | Delivered |
|---------|--------|-----------|
| Chapter picture | 16:9, 1920 x 1080 or larger (1600 px wide is the least accepted), sRGB, JPEG, PNG or WebP | WebP, 1600 and 800 px |
| Trophy | Square, 1024 px, transparent background, sRGB, PNG or WebP | WebP, 512 and 192 px |
| Cover (optional) | 3:4 portrait, 1200 x 1600 (900 px wide is the least accepted), sRGB, showing nothing from any chapter | WebP, 600 and 300 px |
| Social preview | 16:9, 1200 px wide or more, showing nothing from any chapter | JPEG, 1200 px |

Uploads are limited to 25 MB. Each is re-encoded, which drops location, camera, author and editing data, and is stored under a random name. The original file and its name are never stored.

- **Convert to sRGB first.** The colour profile is dropped with the other metadata, so a file in another colour space will shift.
- **Remove metadata and use a neutral file name anyway.** The upload still crosses the network and sits on the machine it came from.
- **Chapter pictures are shown whole.** Nothing is cropped, so the edges and corners will be seen. A small enlarge mark sits in the bottom right corner.
- **Trophy names are shown whole.** Avoid a single word longer than nine letters: on the narrowest phones it breaks in two.
- **Trophy artwork is read at 42 px** on the timeline and at 176 px beside its chapter. It has to work at both.
- **Keep words out of pictures.** Screen readers and small phones cannot use them. A cover is about 104 px wide on a phone.

### Previewing

`?preview=anniversary` opens any of these pages, **for superusers only**, with everything released, whether or not the campaign is on. The site's other previews also open for staff and moderators; `previewing_campaign` keeps this one closed to them. Add `&at=YYYY-MM-DDTHH:MM` to stand at that Eastern time. Links inside keep the preview. `/?preview=anniversary` shows the homepage card. The opening must be finished before the chapters can be previewed; until then the preview lists what is left.

### Turning it on, and off again

1. Deploy. The migrations create one empty table and nothing changes for visitors.
2. Enter the content, read the proof sheet, then check each **Preview at** link.
3. Tick **Campaign is on** on the opening row. It is refused while the opening is unfinished. Nothing is public until the opening's release time.

| To undo | Do this | Effect |
|---------|---------|--------|
| One chapter | Move its release time later | It locks again at once, and so does the Platinum |
| The homepage card | Clear its title, or bring its end time forward | Gone at once; the hub stays |
| The whole campaign | Untick **Campaign is on** | Every page is a 404 and the card goes; content is kept and can be switched back on |
| The code | Revert the merge and deploy | The pages, card and admin go. **Leave the table**: nothing reads it, nothing refers to it, and the content survives for a second try |
| The Trophy List alone | Revert to the version before it and leave migration `0002` in place. The older code reads and saves existing rows, but cannot create one, so make sure all nine exist first. It also keeps the Platinum locked until it has a heading, which it asks for, and its previews open for staff and moderators | The Journey carries on in its earlier layout |
| The table | Not part of a rollback. If it must go, revert the code first and drop the table in a later, separate change | Deletes the content. With the table gone while the code is live, the hub, the sitemap and the Django admin all fail |

## Integration Points

- [Home Page](home-page.md): the card sits below the hero in all four states
- [SEO](../reference/seo-meta-tags.md): the hub joins the sitemap when it opens. Every address shares the one neutral preview image
- [What's New](whats-new.md): `safe_site_path` there also checks this feature's links

## Gotchas and Pitfalls

- **Saved pictures are reachable by address.** Media is served to anyone who has the exact URL. The name is 32 random characters and no public page prints it before release, so it cannot be guessed, but do not paste a preview image's address anywhere.
- **Replaced and cleared pictures stay in storage** under their old random names. If one must be gone, delete the file from the bucket.
- **An early release cannot be fully undone.** Moving the time back locks the page, but not the copies in people's browsers, screenshots or link previews.
- **The collection's title is public from the opening, whatever words it uses.** `test_a_title_that_repeats_a_locked_name_gives_away_nothing_else` holds the pages to that one exception.
- **Finishing a chapter late? Move its release time too.** The time on the row is the date visitors see on the trophy, and on the Platinum. The admin list says so while a chapter is overdue.
- **Nothing here may look earned.** Real trophy lists mark earned trophies with a green edge. These rows use the trophy's metal and say "Unlocked together".
- **Change rows through the admin.** `QuerySet.update()` skips the signal that drops the cached card, which can then be up to 60 seconds behind.
- **Cache only what survives JSON.** Production's cache turns a datetime into a string, and the test cache does not. The card's times are stored as ISO strings for that reason.
- **Never freeze time around Playwright.** freezegun stops the clock its event loop runs on, and it can leave REST framework's rate limiter holding a fake clock for later tests. These tests patch `timezone.now` instead.
- **The pages are `private, no-store`.** An edge or browser copy would outlive a release. Do not add a cache rule for them.

## Cache Keys

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `anniversary:invitation` | 60s | The homepage card's words and window, or `{}` for no card. Dropped when any entry is saved; the window itself is checked on every request |
| `anniversary:overdue:{position}` | 1h | Limits the "due but unfinished" error to one an hour |

## Related Docs

- [Page Principles](../design/page-principles.md): why the card sits below each page's job
- [Testing](../guides/testing.md): running the browser tests
