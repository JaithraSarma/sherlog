# 0007 — Change sources: ReplicaSet revisions for Helm; no Secret access

**Context.** Most incidents follow a change, and the change is the thing an operator can undo. Microsoft's
Gandalf (Li et al., NSDI '20) showed that ranking deployments by time proximity to the fault, by how close
the changed component is to the failing one, and by whether the fault appears only on the new version picks
out bad rollouts reliably; Sherlog's `deploy_timeline` and the pure `correlate.rank` score changes the same
way (0.4 proximity, 0.3 blast radius, 0.3 new-revision signature). The question is where changes come from
without write access, without a Helm or Argo integration, and without reading anything secret. Helm keeps
release history in Secrets (`sh.helm.release.v1.*`), Argo in its own CRDs, Flux in others: following each
would mean a plugin per delivery tool and, for Helm, reading Secrets. **Decision.** The timeline reads what
every delivery path leaves behind in the cluster: ReplicaSet revisions (the `deployment.kubernetes.io/revision`
annotation, creation time, and an image and resource diff against the previous revision), so `helm upgrade`,
`kubectl apply`, Argo and Flux all show up as rollouts; ConfigMaps through a metadata-only list
(`PartialObjectMetadataList`; last write = the newest `managedFields[].time`), so their data is never
fetched; HPA rescales, scale changes and node events from the event stream; and, when repos are configured,
GitHub deployments and completed workflow runs, read-only with an optional token. Secrets are never listed or
read, not even their metadata.

**Consequences.** One code path covers every delivery tool, and the only RBAC needed is `list` on
ReplicaSets, ConfigMaps (metadata), events, Services, Ingresses and workloads. The cost is blind spots, chosen
deliberately: a Secret change is invisible, which hurts the `missing-secret` class (the kubelet's
`CreateContainerConfigError` still names the missing Secret, but nothing dates the change), and a Helm
release that only touched Secrets or CRDs leaves no ReplicaSet behind. Rollbacks re-label an old ReplicaSet
with a new revision but keep its creation time, so they are not dated as changes. Events last about an hour,
so HPA, scale and node changes older than that are gone. Node events live in the `default` namespace; without
RBAC there the timeline reports them as skipped rather than failing. A ConfigMap's `managedFields` time also
moves on metadata-only writes (labels), which can show a change that did not touch the data.
