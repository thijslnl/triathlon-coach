# The nutrition planner

Back to the [README](../README.md).

Enter beforehand what you are going to do, and get back how many carbohydrates
to take when, from which product, and what to bring
([tricoach/nutrition/](../tricoach/nutrition/)).

**Status:** the planner works and is tested, but its tab was removed from the app. For now
it is a Python library; `tests/test_voeding.py` shows how to call it.

> This is a starting point based on general sports nutrition guidelines, meant to
> be tested in training. It is not dietary advice. When in doubt or with stomach
> problems: consult a sports dietitian.

**The algorithm does the maths; the language model explains at most.** Every
number (duration, grams per hour, timing, quantities) comes from Python, and
every threshold is a named constant in [rules.py](../tricoach/nutrition/rules.py).
The same input always gives the same plan. If you want an explanation of 2-3
sentences with it, `explain.py` asks Claude for it (task `nutrition_note`), but
that model gets the finished plan and may not add a single figure to it.

**The duration comes from your own sessions, not from a table.** Comparable
sessions are looked up by power window (cycling, %FTP) or heart rate window
(running), corrected for temperature and scaled to the target distance with
Riegel. You always get a **range** ("3:05-3:25") with the reasoning below it, and
you can override it. For cycling the range is widest: wind is the dominant
uncertainty there and it is not in your history. How much pace heat costs you is
estimated from your own sessions; if there is too little data for that, it falls
back to 0.4% per degree above 18 °C and the app says so.

**Two hard constraints, in this order.** They can contradict each other, so the
order is a choice:

| # | Constraint | What the planner does |
|---|---|---|
| A | **Single-source limit.** Glucose/maltodextrin uses one intestinal transporter and tops out at ~60 g/hour. | If your selection only has single-source products, the advice is capped at 60 g/hour, with the message to add a dual-source product (glucose + fructose, ~1:0.8). With that, the plan can go to 90 g/hour, and up to 120 with a trained gut. |
| B | **Concentration limit.** Sports drink is isotonic around 6-8% carbohydrates; more in the same bottle makes it hypertonic and actually slows down absorption. | The planner first fills as much as possible from drink (carbohydrates, fluid and sodium in one go) but not beyond 8% of the **total** planned fluid volume; the rest moves to gels automatically. If no gel is selected, the plan reports that the target is not met instead of quietly making the bottle stronger. |

That the check is on the *total* volume and not per product is deliberate: a
concentrated sachet (Beta Fuel, 80 g per 500 ml) is fine as soon as you add extra
water to it, which is how it is meant to be used.

**An unknown source counts as single-source.** The Lidl HealthyFit lists four
sugars but no ratio. Such a product is in the database as `onbekend` (unknown)
and is conservatively treated as single-source: a ceiling that is too low costs
some performance, a ceiling that is too high costs you your race.

**Fluid, sodium and caffeine.** Fluid runs from 400 ml/hour in cold weather to
800 ml/hour from 30 °C; sodium from 300 mg/l to 600 mg/l around 25 °C, and only
in heat and longer than three hours up to ~1000 mg/l. The app calculates how much
sodium your products provide and reports a shortage. Caffeine gels are
deliberately planned in the second half and never above 3 mg per kg body weight
(that weight comes from your latest measurement on the Lichaam (body) tab).

**Timing.** First intake after ~30 minutes, not right at the start, then every
20-30 minutes, and in a brick or triathlon T1 and T2 are fixed eating moments:
those are the calmest moments of the race. You cannot take anything while
swimming, so the need is spread over the bike, the run and the transitions.

**Feedback is the most valuable part.** Save a plan with a planned session and
afterwards fill in what you really took and how your stomach reacted (good /
slight discomfort / complaints). After a few sessions you have it in black and
white what *your* gut can handle: "100 g/hour went well on 9 August" weighs more
than any general guideline. The saved plans keep the calculation as JSON, so a
product that changes later does not retroactively change what was once planned.

The verification scenarios are in `tests/test_voeding.py`.
