"""Questions about the whole league: standings, monthly recaps and points by weekday.

The bot answers these itself, without depending on the model. The ledger here is hand-built;
the arithmetic is in the comments.
"""

import json
import os
import unittest
from datetime import date
from unittest.mock import patch

import nl_query

GAMES = ["Zip", "Tango"]
TODAY = date(2026, 12, 26)
MEDALS = {1: ("gold", 3), 2: ("silver", 2), 3: ("bronze", 1)}


class _Sheet:
    def __init__(self, rows):
        self._rows = rows

    def get_all_values(self):
        return self._rows


class _Store:
    """*days* maps a day to {game: [players, best first]}; legacy days only award the first."""

    def __init__(self, days, months=(), extra=()):
        scores = [["day", "user_id", "game", "puzzle_id", "metric_type", "metric_value", "display"]]
        daily = [["day", "posted_at", "summary_json"]]
        for day, games in days.items():
            awards, winners = {}, {}
            for game, players in games.items():
                podium = []
                for place, uid in enumerate(players, 1):
                    scores.append([day, uid, game, "1", "time", str(10 * place), f"0:{10 * place}"])
                    if day < "2026-10-01":
                        if place == 1:
                            row = awards.setdefault(uid, {"wins": 0, "ties": 0})
                            row["wins"] += 1
                    elif place <= 3:
                        medal, points = MEDALS[place]
                        row = awards.setdefault(uid, {"gold": 0, "silver": 0, "bronze": 0, "points": 0})
                        row[medal] += 1
                        row["points"] += points
                        podium.append({"place": place, "user_ids": [uid]})
                winners[game] = {"result": "win", "winners": [{"user_id": players[0], "display": "0:10"}]}
                if podium:
                    winners[game]["podium"] = podium
            payload = {"awards_by_user": awards, "winners_by_game": winners, **dict(extra).get(day, {})}
            if payload.pop("unfinished", False):
                continue
            daily.append([day, "", json.dumps(payload)])
        self.scores, self.daily = _Sheet(scores), _Sheet(daily)
        self.monthly = _Sheet([["month", "posted_at", "summary_json"], *([m, "", json.dumps(s)] for m, s in months)])


# September (trophies): U2 wins 3 games, U1 wins 1.
# October (medals): Thu 1st  Zip U1 U2 U3 -> 3/2/1, Tango U1 U3 U2 -> 3/2/1   U1 6, U2 3, U3 3
#                   Fri 2nd  Zip U2 U1 U3 -> 3/2/1                            U1 2, U2 3, U3 1
#                   Thu 8th  Zip U1 U2 U3 -> 3/2/1                            U1 3, U2 2, U3 1
#   totals: U1 11 (3 gold, 1 silver)   U2 8 (1g 2s 1b)   U3 5 (1 silver, 3 bronze)
# December so far: U3 3, U1 2, U2 1.
DAYS = {
    "2026-09-28": {"Zip": ["U2", "U1"], "Tango": ["U2", "U1"]},
    "2026-09-29": {"Zip": ["U2", "U1"], "Tango": ["U1", "U2"]},
    "2026-10-01": {"Zip": ["U1", "U2", "U3"], "Tango": ["U1", "U3", "U2"]},
    "2026-10-02": {"Zip": ["U2", "U1", "U3"]},
    "2026-10-08": {"Zip": ["U1", "U2", "U3"]},
    "2026-12-25": {"Zip": ["U3", "U1", "U2"]},
}
OCTOBER = [
    "*October 2026*: <@U1> won with 11 pts, 3 ahead of <@U2>.",
    "1. <@U1>  11 pts (:first_place_medal:x3, :second_place_medal:x1, :third_place_medal:x0)",
    "2. <@U2>  8 pts (:first_place_medal:x1, :second_place_medal:x2, :third_place_medal:x1)",
    "3. <@U3>  5 pts (:first_place_medal:x0, :second_place_medal:x1, :third_place_medal:x3)",
]


def _month(month, winner, *, recap="", points=9):
    facts = {"month": month, "standings": [{"user_id": winner, "place": 1, "points": points, "gold": 3}]}
    facts["champion"] = {"user_ids": [winner]}
    return month, {"facts": facts, "standings_text": f"*Monthly results for {month}*", "recap_text": recap}


def _plan(measure, *, aggregation="", subject="all_users", user=None, game=None, preset="all_time", start=None, end=None, group_by="", output="summary", stat=None):
    """A query as the model returns it."""
    date_range = {"preset": preset, "start": start, "end": end}
    return {
        "schema_version": "stats_query_v1", "subject": subject, "user": user, "game": game, "measure": measure,
        "aggregation": aggregation, "date_range": date_range, "group_by": group_by, "output": output,
        "limit": 100, "stat": stat, "unsupported_reason": None,
        "filters": {"user": user, "game": game, "wins_eq": None, "ties_eq": None, "weekdays": [],
                    "primary_only": True, "date_range": date_range},
    }


class _LeagueTest(unittest.TestCase):
    def ask(self, text, *, days=DAYS, months=(), extra=(), plan=None, today=TODAY, user="U1"):
        with patch.object(nl_query, "_openai_plan", return_value=plan) as planner, \
             patch.object(nl_query, "_openai_answer", return_value=None):
            answer = nl_query.answer_nl_query(
                text, user, _Store(days, months, extra), games=GAMES,
                normalize_game=lambda g: (g or "").strip(), today=today,
            )
        self.asked_the_model = planner.called
        return answer


class StandingsTests(_LeagueTest):
    def test_naming_a_month_gives_its_winner_margin_and_standings(self):
        for question in (
            "Hey bot, who won October?",
            "Bot, what were the standings in the month of October?",
            "bot: October standings",
            "Bot, what was the final total score for each player for the month of October?",
            "bot how many points did everyone get in October?",
        ):
            with self.subTest(question):
                self.assertEqual(self.ask(question).splitlines(), OCTOBER)
                self.assertFalse(self.asked_the_model)

    def test_a_trophy_month_is_ranked_by_trophies_and_says_why_there_are_no_points(self):
        lines = self.ask("Bot, what was the final total score for each player for the month of September?").splitlines()
        self.assertEqual(lines[:3], [
            "*September 2026*: <@U2> won with 3 trophies, 2 ahead of <@U1>.",
            "1. <@U2>  :trophy:x3  :necktie:x0",
            "2. <@U1>  :trophy:x1  :necktie:x0",
        ])
        self.assertIn("Points began on October 1, 2026", lines[-1])

    def test_a_month_in_progress_has_a_leader_not_a_winner(self):
        self.assertTrue(self.ask("bot, who's winning?").startswith("*December 2026*: <@U3> leads so far with 3 pts, 1 ahead of <@U1>."))
        self.assertTrue(self.ask("bot, who won yesterday?").startswith("*December 25, 2026*: <@U3> won with 3 pts"))

    def test_a_day_is_over_once_it_is_finalized(self):
        christmas = date(2026, 12, 25)
        self.assertIn("<@U3> won with 3 pts", self.ask("bot, who won today?", today=christmas))
        still_playing = self.ask("bot, who won today?", today=christmas, extra={"2026-12-25": {"unfinished": True}})
        self.assertIn("provisional until the day is finalized", still_playing)

    def test_a_finished_month_repeats_the_standings_that_were_posted(self):
        # The ledger says 11 points; the month was posted with 12.
        answer = self.ask("bot, who won October?", months=[_month("2026-10", "U1", points=12)])
        self.assertIn("<@U1> won with 12 pts", answer)

    def test_level_on_points(self):
        level = {"2026-10-01": {"Zip": ["U1", "U2"], "Tango": ["U2", "U1"]}}
        self.assertIn("<@U1> and <@U2> tied for first with 5 pts.", self.ask("bot, who won October?", days=level))
        # 5 points each: gold and silver beat gold and two bronzes.
        count_back = {
            "2026-10-01": {"Zip": ["U1", "U3", "U2"], "Tango": ["U2", "U1", "U3"]},
            "2026-10-02": {"Zip": ["U4", "U5", "U2"]},
        }
        self.assertIn("<@U1> won with 5 pts, ahead of <@U2> on the tiebreak.", self.ask("bot, who won October?", days=count_back))

    def test_several_months_get_a_block_each(self):
        answer = self.ask("bot, standings for September and October")
        self.assertIn("*September 2026*: <@U2> won with 3 trophies", answer)
        self.assertIn("\n".join(OCTOBER), answer)

    def test_a_period_with_both_scoring_systems_is_ranked_by_first_places(self):
        # U1: 1 trophy + 3 golds; U2: 3 trophies + 1 gold. U1 is ahead on points.
        answer = self.ask("bot, standings since September")
        self.assertTrue(answer.startswith("*Sep 1 to Dec 26, 2026*: <@U1> leads so far with 4 first places, ahead of <@U2> on the tiebreak."), answer)
        self.assertIn("goes by first places", answer)

    def test_monthly_champions(self):
        months = [_month("2026-10", "U1"), _month("2026-11", "U2"), _month("2026-09", "U1")]
        self.assertEqual(self.ask("bot, who won each month?", months=months).splitlines(), [
            "*Monthly champions*", "- September 2026: <@U1>", "- October 2026: <@U1>", "- November 2026: <@U2>",
            "Titles: <@U1> 2, <@U2> 1",
        ])

    def test_no_results(self):
        self.assertEqual(self.ask("bot, who won November?"), "*November 2026*: no finalized results were recorded.")


class RecapTests(_LeagueTest):
    MONTHS = [_month("2026-08", "U1", recap="August wrap."), _month("2026-09", "U2", recap="September wrap."),
              _month("2026-10", "U1", recap="October wrap.")]

    def recaps(self, text, **kwargs):
        return nl_query.slack_messages(self.ask(text, months=self.MONTHS, **kwargs))

    def test_recaps_are_reposted_word_for_word_one_message_per_month(self):
        messages = self.recaps("Bot, can you please repost the monthly recaps you already completed from August, September, and October?")
        self.assertEqual(messages, [
            "*Monthly results for 2026-08*\n\nAugust wrap.",
            "*Monthly results for 2026-09*\n\nSeptember wrap.",
            "*Monthly results for 2026-10*\n\nOctober wrap.",
        ])
        self.assertFalse(self.asked_the_model)

    def test_which_recaps(self):
        for question, months in {
            "bot, repost the September recap": ["2026-09"],
            "bot, show me the monthly recap": ["2026-10"],  # the latest one
            "bot, repost all the monthly recaps": ["2026-08", "2026-09", "2026-10"],
            "bot, recaps from August through September": ["2026-08", "2026-09"],
        }.items():
            with self.subTest(question):
                self.assertEqual([m.splitlines()[0] for m in self.recaps(question)], [f"*Monthly results for {m}*" for m in months])

    def test_a_month_without_a_recap_gets_its_standings(self):
        [message] = self.recaps("bot, show me the December recap")
        self.assertIn("No recap has been posted for December 2026.\n*December 2026*: <@U3> leads so far", message)

    def test_a_day_recap(self):
        posted = {"2026-12-25": {"scores_text": "*Daily results*", "recap_text": "Holiday board."}}
        self.assertEqual(self.ask("bot, repost yesterday's recap", extra=posted), "*Daily results*\n\nHoliday board.")

    def test_long_answers_are_split_at_line_breaks(self):
        lines = [f"line {i} " + "x" * 90 for i in range(100)]
        messages = nl_query.slack_messages("\n".join(lines))
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(m) <= 3900 for m in messages))
        self.assertEqual("\n".join(messages).split("\n"), lines)


class BreakdownTests(_LeagueTest):
    OCTOBER_BY_WEEKDAY = [
        "*Points by weekday, October 2026*",
        "- <@U1>: best on *Thursday*, 9 of 11 pts", "    Thu 9 | Fri 2",
        "- <@U2>: best on *Thursday*, 5 of 8 pts", "    Thu 5 | Fri 3",
        "- <@U3>: best on *Thursday*, 4 of 5 pts", "    Thu 4 | Fri 1",
        "_This period had 2 Thursdays, and fewer of the other days._",
    ]

    def test_points_by_weekday_for_every_player(self):
        for question in (
            "Bot, what was the most successful day of the week for scoring for each player in the month of October?",
            "Bot, what was the most successful day of the week for total pts scoring for each player in the month of October, "
            "in terms of total score across all games?  Remember, gold gives 3 pts.  So I'm after the total pts scored.",
            "Bot, October points by weekday for everyone, eg the Mondays, the Tuesdays, etc",
        ):
            with self.subTest(question):
                self.assertEqual(self.ask(question).splitlines(), self.OCTOBER_BY_WEEKDAY)

    def test_points_by_weekday_for_a_game_or_a_player(self):
        zip_only = self.ask("bot, most successful day of the week for each player in October for Zip?")
        self.assertIn("*Zip points by weekday, October 2026*\n- <@U1>: best on *Thursday*, 6 of 8 pts", zip_only)
        mine = self.ask("bot, what's my best day of the week for points in October?", user="U3")
        self.assertEqual(mine.splitlines()[1:3], ["- <@U3>: best on *Thursday*, 4 of 5 pts", "    Thu 4 | Fri 1"])
        self.assertNotIn("<@U1>", mine)

    def test_other_ways_to_split_points(self):
        by_game = self.ask("bot, best game per player?", plan=_plan("awards", aggregation="max", group_by="game", start="2026-10-01", end="2026-10-31"))
        self.assertIn("- <@U1>: best in *Zip*, 8 of 11 pts\n    Tango 3 | Zip 8", by_game)
        by_month = self.ask("bot, points over time", plan=_plan("awards", aggregation="sum", group_by="month", start="2026-10-01", end="2026-12-31"))
        self.assertIn("- <@U3>: best in *Oct 2026*, 5 of 8 pts\n    Oct 2026 5 | Dec 2026 3", by_month)


class ModelPlanTests(_LeagueTest):
    """What happens to a question the bot leaves to the model, given a query the model has really chosen."""

    def test_it_never_asks_which_game(self):
        october = {"start": "2026-10-01", "end": "2026-10-31"}
        for question, plan, expected in (
            ("bot, tally up October", _plan("score_value", aggregation="sum", group_by="user", stat="count", **october), OCTOBER[0]),
            ("bot, tally October weekdays", _plan("score_value", aggregation="sum", group_by="weekday", stat="best", **october), "*Points by weekday, October 2026*"),
            ("bot, how did my October go", _plan("score_value", aggregation="sum", subject="user", user="me", **october), "*Stats summary* for <@U1>"),
            ("bot, quickest times", _plan("score_value", aggregation="best", stat="best", **october), "- Zip: 0:10 by"),
            ("bot, typical times", _plan("score_value", aggregation="median", stat="median", subject="user", user="me", **october), "- Zip: 0:10 (N=3)"),
        ):
            with self.subTest(question):
                answer = self.ask(question, plan=plan)
                self.assertIn(expected, answer)
                self.assertNotIn("needs a", answer)

    def test_averages_cover_every_player(self):
        answer = self.ask("bot, typical Zip time each", plan=_plan("score_value", aggregation="mean", stat="mean", game="Zip", start="2026-10-01", end="2026-10-31"))
        self.assertEqual(answer.splitlines()[0], "*Zip average*")
        self.assertIn("1. <@U1>  0:13 (N=3)", answer)  # 10, 20 and 10 seconds

    def test_the_month_in_the_question_beats_the_models_dates(self):
        last_month = _plan("awards", aggregation="summary", subject="user", user="me", preset="last_month")
        answer = self.ask("bot, how did my September go?", plan=last_month)
        self.assertIn("Range: 2026-09-01 to 2026-09-30", answer)

    def test_standings_are_not_the_consistency_report(self):
        answer = self.ask("bot, compare the October standings", plan=_plan("placement", aggregation="leaderboard", group_by="user"))
        self.assertEqual(answer.splitlines(), OCTOBER)

    def test_one_games_standings(self):
        answer = self.ask("bot, Tango standings for October", plan=_plan("standings", game="Tango", start="2026-10-01", end="2026-10-31"))
        self.assertIn("*Tango wins leaderboard*", answer)
        self.assertIn("1. <@U1>  3 pts", answer)

    def test_a_player_can_be_mentioned_after_a_name_that_was_not_recognised(self):
        plan = _plan("game_days_played", aggregation="count", subject="user", user="Sam", output="scalar")
        asked = self.ask("bot, how many games did Sam play?", plan=plan)
        self.assertTrue(asked.endswith("?"), asked)
        self.assertIn("for <@U22222222>", self.ask("bot, how many games did Sam play? <@U22222222>", plan=plan))


class RoutingTests(unittest.TestCase):
    def route(self, question):
        spec = nl_query._league_translate(question, GAMES, today=TODAY)
        if spec is None:
            return None
        dr = nl_query._resolve_date_range(nl_query._validate_spec(spec, GAMES), today=TODAY)
        return spec["measure"], dr.start.isoformat(), dr.end.isoformat()

    def test_periods(self):
        december, november = ("2026-12-01", "2026-12-31"), ("2026-11-01", "2026-11-30")
        for question, period in {
            "what are the standings?": december, "who's in the lead?": december, "what's the score?": december,
            "who won last month?": november, "what were the final standings?": november, "standings for November please": november,
            "who's winning this week?": ("2026-12-21", "2026-12-27"), "the standings for the week": ("2026-12-21", "2026-12-27"),
            "who won on December 5th?": ("2026-12-05", "2026-12-05"), "who won October last year?": ("2025-10-01", "2025-10-31"),
            "standings last year": ("2025-01-01", "2025-12-31"), "all-time standings": ("1970-01-01", "2026-12-26"),
        }.items():
            with self.subTest(question):
                self.assertEqual(self.route(question), ("standings", *period))

    def test_anything_with_a_condition_is_left_to_the_model(self):
        for question in (
            "who won?", "who won Zip yesterday?", "how far behind was I in October?", "how many points do I have?",
            "who won October without Pinpoint?", "what were the standings before October?", "who won the first week of October?",
            "standings for last month and this month", "standings by month", "how are points calculated?", "how many points for first place?",
            "who had the most golds in October?", "what place did <@U12345678> finish in October?", "what were the Septmber standings?",
            "who's the last player to post?", "when do you post the monthly recap?", "what day of the week am I fastest at Zip?",
            "what weekday do new puzzles come out?", "Who wins most on Mondays?", "why is the bot broken?",
        ):
            with self.subTest(question):
                self.assertIsNone(self.route(question))


class NamedPeriodTests(unittest.TestCase):
    def test_dates_people_write(self):
        for text, expected in {
            "September": ("2026-09-01", "2026-09-30"), "Sept": ("2026-09-01", "2026-09-30"), "Oct. 2025": ("2025-10-01", "2025-10-31"),
            "August through November": ("2026-08-01", "2026-11-30"), "between Aug and Oct": ("2026-08-01", "2026-10-31"),
            "August and September 2025": ("2025-08-01", "2025-09-30"), "November to January": ("2025-11-01", "2026-01-31"),
            "since October": ("2026-10-01", "2026-12-26"), "Dec 5": ("2026-12-05", "2026-12-05"), "the 5th of October": ("2026-10-05", "2026-10-05"),
            "Dec 30": ("2025-12-30", "2025-12-30"), "Oct 5-12": ("2026-10-05", "2026-10-12"), "2026-10": ("2026-10-01", "2026-10-31"),
            "in May": ("2026-05-01", "2026-05-31"),
        }.items():
            with self.subTest(text):
                period = nl_query._named_period(text, TODAY)
                self.assertEqual((period.start.isoformat(), period.end.isoformat()), expected)

    def test_not_a_whole_month(self):
        for text in ("may I see it", "the first week of October", "before October", "early November", "Feb 30", "maybe later"):
            with self.subTest(text):
                self.assertIsNone(nl_query._named_period(text, TODAY))


class ConversationTests(unittest.TestCase):
    def test_ways_to_address_the_bot(self):
        for text in ("bot: x", "Bot, x", "? x", "?x", "Hey bot, who won October?", "hey bot who won October", "@bot, x", "bot who won?", "Bot can you repost it"):
            self.assertTrue(nl_query.is_nl_query_text(text), text)
        for text in ("Bot got sleepy.", "Hello bot?", "Bot?  Who broke and how?", "Bot says yes?", "Bot can't count", "robot: x", "Bot", "Nice job, bot", "Why did this happen?"):
            self.assertFalse(nl_query.is_nl_query_text(text), text)
        self.assertEqual(nl_query.strip_nl_query_prefix("Hey bot, who won October?"), "who won October?")

    def test_replies_that_answer_the_bots_question(self):
        def follow_up(reply):
            return nl_query.follow_up_question("Which is best?", reply, GAMES, today=TODAY)

        for reply in ("For all games", "all", "All the games, bot.  I'm looking for the total pts across each day.", "Zip", "<@U12345678>", "October", "last month", "bot, everyone"):
            self.assertEqual(follow_up(reply), f"Which is best? {nl_query.strip_nl_query_prefix(reply)}")
        for reply in ("lol", "Boo", "all good", "thanks!", "<@U12345678> your bot is busted again today", "bot, who won October?"):
            self.assertEqual(follow_up(reply), "", reply)


class ModelAnswerTests(unittest.TestCase):
    def answer(self, envelope, mode="responses"):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key", "OPENAI_API_MODE": mode}), \
             patch.object(nl_query, "_call_openai_envelope", return_value=envelope):
            return nl_query._openai_answer("q", {}, "evidence")

    def test_an_answer_cut_off_by_the_token_cap_is_not_posted(self):
        self.assertIsNone(self.answer({"status": "incomplete", "output_text": "October standings: <@U1> has"}))
        self.assertIsNone(self.answer({"choices": [{"finish_reason": "length", "message": {"content": "October"}}]}, mode="chat"))
        self.assertEqual(self.answer({"status": "completed", "output_text": "Done."}), "Done.")

    def test_github_markdown_becomes_slack_formatting(self):
        self.assertEqual(self.answer({"output_text": "## **October**\n**U1** won"}), "*October*\n*U1* won")


if __name__ == "__main__":
    unittest.main()
