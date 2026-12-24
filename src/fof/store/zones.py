"""Shot zones from play-by-play coordinates, for the games stats.nba.com's shot chart has not given us (the
mornings it did not answer, when the games came from ESPN).

The shot chart's own labels follow fixed lines on the floor. Coordinates are tenths of a foot from the basket,
x across and y out from it: the restricted area is everything inside 4 feet, the paint is 16 feet wide and ends
at the free-throw line, a corner three is 22 feet or more out to the side and below the break, and a three from
above the break counts as centre within 18 degrees of straight on. On the 55,706 shots of 2026-27 that have both,
these lines give the shot chart's zone for all but 2.

ESPN's coordinates are whole feet, rounded from the baseline while the basket hangs 5.25 feet in front of it, so
its y reads a quarter of a foot high; its play text gives the distance rounded from the exact spot, which settles
most shots near the 4-foot line. On 25,779 shots of the 147 games both sources have, 98.2% get the shot chart's zone.
"""
from __future__ import annotations

import duckdb

FILL = """
insert or replace into shots (game_id, event_id, player_id, team_id, game_date, season, season_type, period,
                              action_type, shot_type, zone_basic, zone_area, zone_range, distance, loc_x, loc_y, made,
                              derived)
with f as (
    select p.*, g.game_date, g.season, g.season_type, p.shot_value = 3 as three,
           p.y - case when bool_and(p.x % 10 = 0 and p.y % 10 = 0) over (partition by p.game_id)
                      then 2.5 else 0 end as up                                       -- whole feet: ESPN's
    from pbp p join games g using (game_id)
    where g.season = ? and g.status = 3 and p.is_fg and p.person_id > 0
      and p.game_id not in (select game_id from shots where season = ?)),
z as (
    select *, case when three and abs(x) >= 220 and up < 88 then if(x < 0, 'Left Corner 3', 'Right Corner 3')
                   when three and up > 417 then 'Backcourt'
                   when three then 'Above the Break 3'
                   when x * x + up * up < 1600 or shot_distance <= 3 then 'Restricted Area'
                   when abs(x) <= 80 and up <= 138 then 'In The Paint (Non-RA)'
                   else 'Mid-Range' end as basic
    from f)
select game_id, action_number, person_id, team_id, game_date, season, season_type, period, sub_type,
       shot_value || 'PT Field Goal', basic,
       case when basic = 'Left Corner 3' then 'Left Side(L)' when basic = 'Right Corner 3' then 'Right Side(R)'
            when basic = 'Backcourt' then 'Back Court(BC)'
            when basic <> 'Above the Break 3' then ''                                 -- nothing reads a two's side
            when abs(x) <= 0.3249 * up or x = 0 then 'Center(C)'
            when x < 0 then 'Left Side Center(LC)' else 'Right Side Center(RC)' end,
       '', round(shot_distance), round(x), round(y), shot_result = 'Made', true
from z"""


def fill(con: duckdb.DuckDBPyConnection, season: str) -> int:
    """Shot rows from play-by-play for the season's finished games without a shot chart. -> rows added. The rows
    are marked `derived` and made again each build, so a shot chart that arrives later takes their place."""
    con.execute(FILL, [season, season])
    return con.execute("select count(*) from shots where season = ? and derived", [season]).fetchall()[0][0]
