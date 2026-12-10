# Result history

`evals/results/<arm>/` holds only the latest replay of the committed cassettes, so earlier result sets live in
git. This file points at the ones later results replaced, so none disappears silently. Every row is a replay of
live Groq recordings (`openai/gpt-oss-120b`) on synthetic fixtures: spot checks, not capability estimates.

## Sherlog arm, n=2, original four scenarios (Task 9)

Recorded at e1efd47, results at f1823a3 (`git show f1823a3:evals/results/sherlog/summary.md`). Fixtures
were those of that commit; upstream-redis-down's have not changed since, but its prompts have.

| scenario | run 0 | run 1 | mean overall |
|---|---|---|---|
| bad-configmap-checkout | config-error, configmap/checkout-config, 1.00 | same, 1.00 | 1.00 |
| bad-image-tag-frontend | image-pull, deployment/frontend, 1.00 | same, 1.00 | 1.00 |
| oomkill-cartservice | memory-limit, deployment/cartservice, 1.00 | same, 1.00 | 1.00 |
| upstream-redis-down | readiness-probe, no culprit, 0.70 | readiness-probe, deployment/cartservice, 0.55 | 0.62, accuracy 0 |

upstream-redis-down was the honest negative result of Task 9: both runs named the symptom (the readiness
probe) rather than the cause (the dependency), and two follow-up calls asked for fixtures it did not have.

## Sherlog arm, n=1, thirteen scenarios (Task 10)

Recorded at b23c159, results at 7e78ca8. Replaced the n=2 cassettes of the four original scenarios
(the Task 10 pre-fixes changed refusal-turn prompts). upstream-redis-down was not recorded (Groq quota); its
Task 9 cassette was deleted as stale, so it reads "not recorded" until it is recorded again.
