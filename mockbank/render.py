"""Legacy-markup helpers.

The point of this module is to make the mock app *authentically* hostile to
automation in the ways Section 1 of the brief describes, rather than
cartoonishly hostile:

  - Server-generated control ids that change on every render, in the style of
    ASP.NET WebForms (`ctl00_ContentPlaceHolder1_grd_r3_c2_ab41`). Any locator
    strategy keyed on `id` is guaranteed to break on the second render. This is
    the single most important hostile property: it forecloses the lazy answer.

  - No `data-testid`, no ARIA, no semantic elements.

  - Inputs are NOT associated with their labels via `for=`/`id=`. The label sits
    in an adjacent table cell, exactly as in a 2004 table-layout form. The
    consequence is that such an input has an *empty accessible name*, so a
    role+name locator cannot resolve it and the resolver must fall back to
    label-proximity. Buttons, by contrast, carry their text and DO resolve by
    role+name.

That asymmetry is deliberate: it is what makes a ranked multi-strategy resolver
load-bearing rather than decorative.
"""

from __future__ import annotations

import random
import string


def control_id(prefix: str) -> str:
    """A plausible WebForms-style control id that is unstable across renders."""
    noise = "".join(random.choices(string.hexdigits.lower(), k=4))
    return f"ctl00_ContentPlaceHolder1_{prefix}_{noise}"


def money(value) -> str:
    return f"${value:,.2f}"
