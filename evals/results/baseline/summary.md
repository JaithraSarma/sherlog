# Eval summary: baseline arm

1 run(s) per scenario. Capability metrics cover scored runs only; framework errors are counted, not scored. 95% CI: percentile bootstrap, 10000 resamples, seed 7. Replayed tool fixtures check plumbing, not capability (ADR 0010).

| scenario | arm | scored/expected | mean overall [95% CI] | accuracy | near-miss | evidence P/R | tool calls | tokens | wildcard/misses | flags |
|---|---|---|---|---|---|---|---|---|---|---|
| bad-image-tag-frontend | baseline | 1/1 | 1.00 [1.00, 1.00] | 1.00 | 0.00 | 1.00/1.00 | 1.0 | 0 | 0/0 | synthetic |
| oomkill-cartservice | baseline | 1/1 | 0.70 [0.70, 0.70] | 0.00 | 0.00 | 1.00/1.00 | 1.0 | 0 | 0/0 | synthetic |
