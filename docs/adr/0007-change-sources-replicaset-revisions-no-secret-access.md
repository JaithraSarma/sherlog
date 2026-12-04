# 0007 — Change sources: ReplicaSet revisions for Helm; no Secret access; score ranks, evidence blames

**Context.** Most incidents follow a change, and the change is the thing an operator can undo. The question
is where changes come from without write access, without a Helm or Argo integration, and without reading
anything secret, and when one may be blamed. Helm keeps release history in Secrets
(`sh.helm.release.v1.*`), Argo in its own CRDs, Flux in others: following each would mean a plugin per
delivery tool and, for Helm, reading Secrets. A first design blamed the top-ranked change whenever its score
passed 0.5. Review showed that this blamed the wrong change in most realistic cases. A rollout of the failing
workload scores above 0.5 for nearly two days. A completed rollout (every pod on the new revision) scored the
full "new revision" signal without anything to compare it with. An HPA reacting to the incident outranked
the cause. And a recent change with no bearing on the failure suppressed the upstream-dependency diagnosis.

**Decision.** The timeline reads what every delivery path leaves in the cluster:
- ReplicaSet revisions (`deployment.kubernetes.io/revision`, creation time, and a structured diff against
  the previous revision: image, requests/limits, the *names* of env vars whose value or source changed, and
  the ConfigMaps/Secrets the template started or stopped referencing; a restart-only revision is labelled as
  such), so `helm upgrade`, `kubectl apply`, Argo and Flux all show up as rollouts. Env values are compared
  in code and never emitted, stored or logged;
- ConfigMaps through a metadata-only list (`PartialObjectMetadataList`; last write is the newest
  `managedFields[].time`, field manager reduced to a known-tool enum, plus the workloads that mount them),
  so their data is never fetched;
- HPA rescales, scale changes and node events from the event stream;
- GitHub Deployments, and successful runs of the workflows named as deploy workflows. A deploy is folded
  into the rollout it triggered.

Secrets are never listed or read; a Secret reference is only a name in the pod template.

Relations are directional: `upstream` is what the failing workload calls or runs on, `downstream` its
callers. Both have the same blast radius (0.6) but only an upstream change can explain an upstream failure.

`correlate.rank` orders changes by 0.4·proximity + 0.3·blast radius + 0.3·new-revision signature. The
score orders changes, is not a probability, and never decides blame on its own. Blame comes from evidence
(`correlate.blameable`):
- **Causal ordering.** A change after the alert started is never blamed.
- **A reaction is not a cause.** HPA and scale changes are listed but never blamed.
- **GitHub deploys are supporting evidence only.** A `github/x` deploy is not a cluster object, so it is
  never a culprit.
- **Contrast.** Following Gandalf (Li et al., NSDI '20), the signature is 1.0 only when the failing pods all
  run the new revision while other pods run another one. Without that contrast it is neutral, and failing
  pods only on another revision veto the rollout.
- **Evidence beyond timing.** Otherwise a change must rank at least 0.5 and have evidence that fits the
  diagnosed category: a *decrease* of the memory (CPU) limit for memory (CPU) trouble (requests only reserve
  capacity; a limit added where none was set counts as a decrease); an image diff for a pull failure, an app
  crash or a code regression; an env change for a config error or an app crash; a changed config reference
  or an edited ConfigMap the failing workload reads for a config error or
  a missing Secret; an upstream change for an upstream failure.

The rules baseline keeps a rule's own culprit, such as the changed ConfigMap or the described workload. Only
when the rule names none does it take the top blameable change. Refused connections are an upstream failure
unless the evidence points at the workload itself: contrast, an env var whose old or new value addressed a
Service (matched in code with the dependency graph's address parser; only the name is emitted, as
`env_addresses_changed`), or a changed config reference. An ordinary image deploy, a routine env change
(LOG_LEVEL) or an edited ConfigMap of unknown contents does not. New refused connections right after such an
address or reference change are a config error blamed on that rollout, so a bad `REDIS_ADDR` sends the
operator to the rollout rather than to a healthy Redis.

**Consequences.** One code path covers every delivery tool. The only RBAC needed is `list` on ReplicaSets,
ConfigMaps (metadata), events, Services, Ingresses and workloads. Fewer changes are blamed, and each blame
can say why.

Some blind spots were chosen deliberately:
- A Secret change is invisible, which hurts the `missing-secret` class. The kubelet's
  `CreateContainerConfigError` still names the missing Secret, but nothing dates the change.
- A Helm release that only touched Secrets or CRDs leaves no ReplicaSet behind.
- Rollbacks keep an old ReplicaSet's creation time, so they are not dated.
- Events last about an hour.
- Node events live in `default`. Without RBAC there, and when GitHub is down or rate-limiting, the timeline
  reports the source as skipped rather than failing.
- A completed bad rollout (no contrast) is blamed only through a diff that fits the category; a template
  change outside image, resources, env and config references ("other template fields changed") is listed
  but not blamed, and `kubectl rollout restart` never is.
- StatefulSets and DaemonSets roll out through ControllerRevisions, which are not read, so a StatefulSet
  dependency's rollout is invisible.
