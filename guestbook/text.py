"""One plain line of up to 160 characters, and nothing changed behind the writer's back.

The answer is stored as typed and escaped where it is shown, so "<3" survives and a tag is just words. The only tidying is
what a reader could not see: line breaks and runs of spaces become one space, and an accent typed as two characters becomes
the one it looks like. The preview shows the result, so what is agreed to is what is stored.

A CHARACTER IS A UNICODE CODE POINT, here and in guestbook.js (`[...text].length`). Most emoji are one; a family or a flag
is several. Too long is refused with the text left in the box. Never cut: half a sentence is not what anyone signed, which is
why the box has no `maxlength` (browsers use it to cut a paste without saying so).
"""
import re
import unicodedata

from trophies.services.comment_service import CommentService

from .models import TEXT_MAX

#: What no reader, and no founder approving it, could see: marks that reorder the text, text written in invisible letters.
_HIDDEN = {'Cc', 'Cf', 'Cs', 'Co'}
#: The ones real writing needs: the joiners in emoji families and in Persian, and the direction marks an Arabic or Hebrew keyboard adds.
_NEEDED = dict.fromkeys(map(ord, '\u200c\u200d\u200e\u200f\u061c'))
#: England, Scotland and Wales: a black flag, then letters no one can see.
_FLAG = re.compile('\U0001f3f4[\U000e0020-\U000e007e]{1,8}\U000e007f')


class TextRefused(ValueError):
    """Carries a sentence fit to show the writer."""


def clean(raw):
    text = ' '.join(unicodedata.normalize('NFC', raw or '').split())
    if not any(unicodedata.category(c)[0] in 'LNPS' for c in text):
        raise TextRefused('Write an answer first.')
    seen = text.translate(_NEEDED)
    if any(unicodedata.category(c) in _HIDDEN for c in _FLAG.sub('', seen)):
        raise TextRefused('That has hidden characters in it, often from copying and pasting. Type it instead.')
    if len(text) > TEXT_MAX:
        raise TextRefused(f'That is {len(text)} characters. The most is {TEXT_MAX}.')
    if CommentService.check_banned_words(seen)[0]:      # which word is not said: it would teach a way around the list
        raise TextRefused('That has a word we do not allow. Please put it another way.')
    return text
