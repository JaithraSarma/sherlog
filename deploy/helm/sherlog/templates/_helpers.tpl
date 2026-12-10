{{- define "sherlog.labels" -}}
app.kubernetes.io/name: sherlog
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "sherlog.selector" -}}
app.kubernetes.io/name: sherlog
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Required, so a missing image fails the render instead of the pods (InvalidImageName) much later. */}}
{{- define "sherlog.image" -}}
{{- $repository := required "image.repository is required (e.g. ghcr.io/<owner>/sherlog)" .Values.image.repository -}}
{{- if .Values.image.digest -}}
{{ $repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ $repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end -}}

{{/* Pod-level hardening shared by every pod (PSS restricted). */}}
{{- define "sherlog.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 65532
runAsGroup: 65532
fsGroup: 65532
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "sherlog.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
privileged: false
capabilities:
  drop: [ALL]
{{- end -}}

{{/*
The secret files one component may mount, checked against what its code reads (src/sherlog): the api checks
webhook, Slack-signature and read-API credentials; the worker calls the LLM providers, Slack, GitHub and
Cloudflare; the migrate and maintain jobs open the database, and maintain also embeds confirmed verdicts with
Cloudflare when incident memory is on. A key listed for the wrong component fails the render, so the
internet-facing api never holds an LLM key and the worker, which reads attacker-influenced cluster data, never
holds the api's bearer tokens. "migrate" mounts `secret.files.jobs` without the Cloudflare token it never reads.
Called with (dict "ctx" $ "component" "api"|"worker"|"jobs"|"migrate").
*/}}
{{- define "sherlog.secretFiles" -}}
{{- $allowed := dict
  "api" (list "database_url" "alertmanager_token" "api_read_token" "slack_signing_secret" "user_hash_salt")
  "worker" (list "database_url" "slack_bot_token" "github_token" "cf_api_token")
  "jobs" (list "database_url" "cf_api_token") -}}
{{- $source := ternary "jobs" .component (eq .component "migrate") -}}
{{- $files := index .ctx.Values.secret.files $source | default list -}}
{{- /* An empty `items` would mount every key of the Secret, the opposite of the intent. */ -}}
{{- if not (has "database_url" $files) }}
{{- fail (printf "secret.files.%s must include database_url" $source) }}
{{- end }}
{{- range $files }}
{{- if not (or (has . (index $allowed $source)) (and (eq $source "worker") (hasSuffix "_api_key" .))) }}
{{- fail (printf "secret.files.%s: %s is not read by the %s component" $source . $source) }}
{{- end }}
{{- end }}
{{- if eq .component "migrate" }}
{{- $files = without $files "cf_api_token" }}
{{- end }}
{{- toJson $files -}}
{{- end -}}

{{/*
Env for one component: the plain settings, the provider list (worker only), and SHERLOG_<KEY>_FILE for each
mounted secret named after a setting. Secret-looking names in `config` fail the render, so a token can't land
in a pod spec (where `kubectl describe` shows it) by mistake.
*/}}
{{- define "sherlog.env" -}}
{{- range $name, $value := .ctx.Values.config }}
{{- if regexMatch "(?i)(TOKEN|SECRET|SALT|API_KEY|DATABASE_URL|PASSWORD)" $name }}
{{- fail (printf "config.%s looks like a secret: put it in the Secret and list its key in secret.files" $name) }}
{{- end }}
{{- if ne (toString $value) "" }}
- name: {{ $name }}
  value: {{ toString $value | quote }}
{{- end }}
{{- end }}
{{- include "sherlog.checkMemory" .ctx }}
{{- if and .ctx.Values.memory.enabled (has .component (list "worker" "jobs")) }}
- name: SHERLOG_MEMORY_ENABLED
  value: "true"
{{- end }}
{{- if eq .component "worker" }}
- name: SHERLOG_LLM_PROVIDERS
  value: {{ toJson .ctx.Values.llmProviders | quote }}
{{- end }}
{{- range (include "sherlog.secretFiles" . | fromJsonArray) }}
{{- if not (hasSuffix "_api_key" .) }}
- name: {{ printf "SHERLOG_%s_FILE" (upper .) }}
  value: {{ printf "/var/run/secrets/sherlog/%s" . | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{- define "sherlog.volumeMounts" -}}
- name: tmp
  mountPath: /tmp
- name: secrets
  mountPath: /var/run/secrets/sherlog
  readOnly: true
{{- end -}}

{{/* Called with (dict "ctx" $ "component" ...), like sherlog.env. */}}
{{- define "sherlog.volumes" -}}
# The only writable path: the root filesystem is read-only.
- name: tmp
  emptyDir:
    sizeLimit: 64Mi
- name: secrets
  secret:
    secretName: {{ .ctx.Values.secret.name }}
    # Owner root, group fsGroup (65532): the group bit is what lets the non-root process read them.
    defaultMode: 0440
    items:
      {{- range (include "sherlog.secretFiles" . | fromJsonArray) }}
      - key: {{ . }}
        path: {{ . }}
      {{- end }}
{{- end -}}

{{/*
Incident memory (ADR 0013) has one switch, `memory.enabled`, so the worker and the maintain job cannot disagree.
On, both embed with Workers AI, so both need the Cloudflare token and the account id.
*/}}
{{- define "sherlog.checkMemory" -}}
{{- if hasKey .Values.config "SHERLOG_MEMORY_ENABLED" }}
{{- fail "set memory.enabled, not config.SHERLOG_MEMORY_ENABLED" }}
{{- end }}
{{- if .Values.memory.enabled }}
{{- range (list "worker" "jobs") }}
{{- if not (has "cf_api_token" (index $.Values.secret.files . | default list)) }}
{{- fail (printf "memory.enabled needs cf_api_token in secret.files.%s" .) }}
{{- end }}
{{- end }}
{{- if not .Values.config.SHERLOG_CF_ACCOUNT_ID }}
{{- fail "memory.enabled needs config.SHERLOG_CF_ACCOUNT_ID" }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
A ServiceAccount token that lives an hour and is rotated by the kubelet, mounted at the in-cluster config path
the kubernetes client reads; for pods that read the cluster (the worker, and maintain with memory on).
*/}}
{{- define "sherlog.kubeApiMount" -}}
- name: kube-api-access
  mountPath: /var/run/secrets/kubernetes.io/serviceaccount
  readOnly: true
{{- end -}}

{{- define "sherlog.kubeApiVolume" -}}
- name: kube-api-access
  projected:
    defaultMode: 0440
    sources:
      - serviceAccountToken:
          path: token
          expirationSeconds: 3600
      - configMap:
          name: kube-root-ca.crt
          items:
            - key: ca.crt
              path: ca.crt
      - downwardAPI:
          items:
            - path: namespace
              fieldRef:
                fieldPath: metadata.namespace
{{- end -}}
