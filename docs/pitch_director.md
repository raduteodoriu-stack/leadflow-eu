# LeadFlow EU: the pitch for a RevOps Director

The [3-minute pitch](pitch.md) proves *how* LeadFlow works. A RevOps Director cares more about
*what decision it drives, whether people will trust it, whether the team will adopt it, and
what it is worth*. This version follows that order: **problem → finding → decision → value →
rollout**, with the proof in one sentence. About 310 words, roughly 2 minutes 15 seconds.

| Time | Part |
|---|---|
| 0:00 | The problem |
| 0:25 | The finding |
| 0:55 | The decision |
| 1:15 | The value |
| 1:40 | The rollout |
| 2:05 | Close |

## Script

**(0:00) The problem.** Every sales team says it answers leads fast. Few can prove it, and
fewer can say *which* leads they answer slowly. I modelled a B2B software company selling in
Spain, Portugal and France, where leads were routed by hand and the CRM, the routing and the
reports disagreed, so every pipeline meeting started with "whose number is right?"

**(0:25) The finding.** I built the routing and the measurement end to end, and the first
thing it showed is that one SLA number hides the real problem. The team keeps its eight-hour
promise 92% of the time. But only half of the most urgent leads, P1 demo requests, got a call
within the hour: 6 of 12. The leads most likely to buy wait the longest relative to what they need.

**(0:55) The decision.** That turns into a concrete test: send P1 leads to whoever is free
rather than to the next name in the rotation, alert the Sales Manager at 30 minutes, run it for
four weeks, and measure it the same way.

**(1:15) The value.** The change costs nothing but a routing rule. With deal sizes of €15k to
€150k, it pays for itself if one extra P1 lead a quarter becomes a deal. And because every
number reconciles back to the source, the meeting is about the decision, not the data.

**(1:40) The rollout.** I'd roll it out with the Sales Manager, not to them: agree the rule
together, show each rep only their own leads, give the manager a daily list of leads to call
now, and review the numbers weekly for the first month. Rules are versioned, so any change
is one decision with a date on it.

**(2:05) Close.** That's what I'd bring to your team: find the gap a headline number hides,
turn it into a decision, and make the numbers trustworthy enough that people act on them.

## The proof, in one sentence

Before writing any code I wrote down the expected result of 100 test enquiries and 69 edge
cases, and every layer (engine, database, reporting model and dashboard) is checked against
it automatically, so the dashboard shows on its front page whether today's numbers balanced.

## Facts behind the numbers

| Said | Source |
|---|---|
| 92% promise kept | SLA attainment 58 ÷ 63 = 92.1% (`kpi_definitions.md`, KPI 20) |
| 6 of 12 P1 within the hour | `reporting.fact_lead`: P1 target met 6, missed 6; overall target hit rate 44 ÷ 65 = 67.7% |
| €15k–€150k deal size | MoP Cloud scenario (RLR-001 business context). An assumption, not a result |
| "One extra deal pays for it" | Break-even logic, not a forecast. The real lift is what the four-week test measures |

All data is synthetic. Say so plainly if asked: the numbers show what the system *reveals*,
not how a real team performs.

## Director follow-up questions (short answers)

**"How would you get the reps to adopt it?"**
They see only their own leads, and the list tells them who to call now, so it saves them time
before it measures them. The Sales Manager co-owns the rules. A disputed breach is checked
against the audit trail in a minute; if the rep is right, the rule changes, not the report.

**"Why build this instead of LeanData, Chili Piper or HubSpot's own routing?"**
For six reps I'd start with HubSpot workflows and round-robin. What I built is the logic and,
more importantly, the measurement: working-time SLAs, a reason for every decision, and numbers
that reconcile. That carries over to any routing tool; buy the tool when volume justifies it.

**"Round-robin ignores capacity. What if one rep has twice the load?"**
Correct, and it's the next rule I'd add: weight the rotation by open leads and skip anyone
over a threshold. The P1 "whoever is free" test is the first step in that direction.

**"Your review queue keeps growing. Who owns it?"**
In the test data no review case is ever closed, so the chart only goes up (it's documented
as a known limit). In a real team that chart is the point: the queue is split by owner
(RevOps 13, Sales Manager 12), and I'd give it an ageing target, for example cleared within
one working day, and put the oldest case on the manager's daily list.

**"What would you measure next?"**
Lead-to-meeting and lead-to-opportunity conversion by priority, once deals flow from the CRM.
That's the bridge to the next project, Revenue Leak Radar, which follows the lead after it
becomes a deal.

**"What's the real impact?"**
I won't put a revenue number on synthetic data. What I can show is the method: the gap, the
test that would close it, and numbers good enough to judge the result. At Cint I [add one real
example where you found a hidden gap and changed a process].
