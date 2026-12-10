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

{{- define "sherlog.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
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
Env for every container: the plain settings, the provider list, and SHERLOG_<KEY>_FILE for each mounted
secret named after a setting. Secret-looking names in `config` fail the render, so a token can't land in a
pod spec (where `kubectl describe` shows it) by mistake.
*/}}
{{- define "sherlog.env" -}}
{{- range $name, $value := .Values.config }}
{{- if regexMatch "(?i)(TOKEN|SECRET|SALT|API_KEY|DATABASE_URL|PASSWORD)" $name }}
{{- fail (printf "config.%s looks like a secret: put it in the Secret and list its key in secret.files" $name) }}
{{- end }}
{{- if ne (toString $value) "" }}
- name: {{ $name }}
  value: {{ toString $value | quote }}
{{- end }}
{{- end }}
- name: SHERLOG_LLM_PROVIDERS
  value: {{ toJson .Values.llmProviders | quote }}
{{- range .Values.secret.files }}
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

{{- define "sherlog.volumes" -}}
# The only writable path: the root filesystem is read-only.
- name: tmp
  emptyDir:
    sizeLimit: 64Mi
- name: secrets
  secret:
    secretName: {{ .Values.secret.name }}
    # Owner root, group fsGroup (65532): the group bit is what lets the non-root process read them.
    defaultMode: 0440
    items:
      {{- range .Values.secret.files }}
      - key: {{ . }}
        path: {{ . }}
      {{- end }}
{{- end -}}
