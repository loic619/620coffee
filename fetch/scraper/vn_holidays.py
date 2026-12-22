"""Vietnamese public holidays, as days off actually granted (619 register #454).

Why: the Vietnamese physical market (Buon Ma Thuot / HCM cash, FOB R2, pepper)
does not publish on public holidays, so acaphe's VN block goes quiet. The
stale-VN alert in `acaphe_poller._vn_absent_alert` counted only weekends as
legitimate silence, so Tet (five weekdays) went red after 26 hours.

Why a committed table and not a rule or a library: Tet and the Hung Kings day
are lunar, and the days actually taken off are set each year by a Government
decision on a Ministry of Home Affairs proposal (bridging days, compensatory
days when a holiday falls on a weekend). No lunar or holiday library is
installed on the VPS worker (its venv holds requests and playwright only), and
a calculated lunar date would still miss the bridging days. So the table lists
the WEEKDAY dates off for the public sector, the schedule private employers are
encouraged to follow; weekends are already excluded by the caller.

Sources, accessed 2026-12-22 (search-engine summaries of the pages; the
Government portal itself was not reachable from the build sandbox):
  - 2026 schedule (Tet 14-22 Feb, 30 Apr-1 May, National Day 29 Aug-2 Sep with
    31 Aug swapped): Government portal, "Ministry of Home Affairs announces 2026
    holiday schedule",
    https://en.baochinhphu.vn/ministry-of-home-affairs-announces-2026-holiday-schedule-111251017163421877.htm
  - Hung Kings 2026 (Sun 26 Apr, compensated Mon 27 Apr): Lao Dong,
    https://news.laodong.vn/du-lich/cong-dong/lich-nghi-gio-to-hung-vuong-2026-va-dip-304-15-chinh-thuc-1666354.html
  - Tet 2027 (4-10 Feb) and National Day 2027 (2-3 Sep + weekend): Vietnam
    News, "Holiday schedules for Vietnamese Culture Day, Lunar New Year,
    National Day approved",
    https://vietnamnews.vn/society/1801150/holiday-schedules-for-vietnamese-culture-day-lunar-new-year-national-day-approved.html
  - Hung Kings 2027 = 10th day of the 3rd lunar month = Fri 16 Apr 2027:
    VietnamPlus, https://www.vietnamplus.vn/to-chuc-chuoi-hoat-dong-van-hoa-nghe-thuat-dip-gio-to-hung-vuong-nam-2027-post1144218.vnp
  - Fixed solar days (1 Jan, 30 Apr, 1 May, 2 Sep): Labour Code art. 112.

What the table is for is MARKET silence, so it is checked against what acaphe
actually published (619 `frontend/public/data/acaphe_quotes_archive.json`):
  - Tet 2026: the Vietnamese page has rows on 12 Feb then 23 Feb (619 handoff
    2026-09-24__data-engineer__quotes-that-restate-yesterday.md);
  - National Day 2026: no quote between Sat 29 Aug and 4 Sep;
  - Vietnamese Culture Day (24 Nov, a public holiday from 2026) is NOT in the
    table: acaphe published an R2 quote that day (2026-11-24, local 14:16,
    BMT 70500-71000, down from 71500-72000), so the market traded.

Maintenance: extend the table once the Government approves the next year's
schedule (Tet is usually decided in the autumn before). `COVERED_THROUGH` is
the last day the table vouches for; past it `is_vn_holiday` still answers from
the fixed solar days but cannot know Tet, and 620's tests go red 60 days before
that date so the gap is seen, not discovered during Tet.
"""
from __future__ import annotations

from datetime import date

# Weekday dates only (Sat/Sun are excluded by the caller anyway).
VN_PUBLIC_HOLIDAYS: dict[date, str] = {
    # 2026
    date(2026, 1, 1): "New Year",
    date(2026, 2, 16): "Tet (break 14-22 Feb)",
    date(2026, 2, 17): "Tet, 1st day of the lunar year",
    date(2026, 2, 18): "Tet (break 14-22 Feb)",
    date(2026, 2, 19): "Tet (break 14-22 Feb)",
    date(2026, 2, 20): "Tet (break 14-22 Feb)",
    date(2026, 4, 27): "Hung Kings (26 Apr is a Sunday; compensatory day)",
    date(2026, 4, 30): "Reunification Day",
    date(2026, 5, 1): "Labour Day",
    date(2026, 8, 31): "National Day break (swapped working day)",
    date(2026, 9, 1): "National Day break",
    date(2026, 9, 2): "National Day",
    # 2027
    date(2027, 1, 1): "New Year",
    date(2027, 2, 4): "Tet (break 4-10 Feb)",
    date(2027, 2, 5): "Tet (break 4-10 Feb)",
    date(2027, 2, 8): "Tet (break 4-10 Feb; 6 Feb is the 1st day of the lunar year)",
    date(2027, 2, 9): "Tet (break 4-10 Feb)",
    date(2027, 2, 10): "Tet (break 4-10 Feb)",
    date(2027, 4, 16): "Hung Kings (10th day of the 3rd lunar month)",
    date(2027, 4, 30): "Reunification Day",
    # 1 May 2027 is a Saturday: compensatory day not yet announced.
    date(2027, 9, 2): "National Day",
    date(2027, 9, 3): "National Day break",
}

#: Last date the table is complete for (lunar holidays included).
COVERED_THROUGH = date(2027, 12, 31)

# Solar-calendar days that recur every year, used past COVERED_THROUGH.
_FIXED_MONTH_DAYS = {(1, 1), (4, 30), (5, 1), (9, 2)}


def is_vn_holiday(d: date) -> bool:
    """True when `d` is a Vietnamese public day off (a weekday in the table).

    Past COVERED_THROUGH only the fixed solar days are known.
    """
    if d <= COVERED_THROUGH:
        return d in VN_PUBLIC_HOLIDAYS
    return (d.month, d.day) in _FIXED_MONTH_DAYS
