{{/*
Shared naming, labels, and the two env blocks every application pod needs.
*/}}

{{- define "sep.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "sep.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name (include "sep.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "sep.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
app.kubernetes.io/name: {{ include "sep.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: sep-registry
{{- end -}}

{{/* Name of the Secret to read credentials from. */}}
{{- define "sep.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else -}}
{{- printf "%s-secrets" (include "sep.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "sep.configMapName" -}}
{{- printf "%s-config" (include "sep.fullname" .) -}}
{{- end -}}

{{/* Stable in-cluster hostnames. */}}
{{- define "sep.postgresHost" -}}
{{- printf "%s-postgres" (include "sep.fullname" .) -}}
{{- end -}}

{{- define "sep.manticoreHost" -}}
{{- printf "%s-manticore" (include "sep.fullname" .) -}}
{{- end -}}

{{- define "sep.ollamaHost" -}}
{{- printf "%s-ollama" (include "sep.fullname" .) -}}
{{- end -}}

{{/*
The image tag. Defaults to the chart's appVersion so a bare `helm install`
works, but CD always overrides it with the commit SHA — that is what makes
`helm rollback` restore a known set of binaries rather than whatever `latest`
happens to point at today.
*/}}
{{- define "sep.imageTag" -}}
{{- .Values.image.tag | default .Chart.AppVersion -}}
{{- end -}}

{{/*
Credential env vars. POSTGRES_* are declared before DATABASE_URL on purpose:
Kubernetes expands $(VAR) in a later env value from an earlier one in the same
container, which lets DATABASE_URL be assembled at runtime without the password
ever appearing in a ConfigMap or in `helm get values`.

Usage: {{- include "sep.dbEnv" . | nindent 12 }}
*/}}
{{- define "sep.dbEnv" -}}
- name: POSTGRES_USER
  valueFrom:
    secretKeyRef:
      name: {{ include "sep.secretName" . }}
      key: POSTGRES_USER
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "sep.secretName" . }}
      key: POSTGRES_PASSWORD
- name: POSTGRES_DB
  valueFrom:
    secretKeyRef:
      name: {{ include "sep.secretName" . }}
      key: POSTGRES_DB
- name: DATABASE_URL
  value: "postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@{{ include "sep.postgresHost" . }}:{{ .Values.postgres.port }}/$(POSTGRES_DB)"
{{- end -}}

{{/*
Config every application pod reads. AI_AGENTS_URL is pointed at the agent
Service; the four pipeline services still treat it as optional and skip their
AI pass when it does not answer, so the agent layer being down is never an
outage.
*/}}
{{- define "sep.commonEnv" -}}
- name: PIPELINE_VERSION
  value: {{ .Values.config.pipelineVersion | quote }}
- name: AI_AGENTS_URL
  value: "http://{{ include "sep.fullname" . }}-ai-agents:{{ (index .Values.services "ai-agents").port }}"
- name: AI_AGENTS_ENABLED
  value: {{ .Values.config.ai.enabled | quote }}
- name: AI_AGENTS_TIMEOUT_SECONDS
  value: {{ .Values.config.ai.timeoutSeconds | quote }}
- name: AI_AGENTS_PROBE_TIMEOUT_SECONDS
  value: {{ .Values.config.ai.probeTimeoutSeconds | quote }}
{{- end -}}

{{/*
An init container that blocks until a dependency's /health (or TCP port)
answers. This is how the chart reproduces compose's `depends_on:
condition: service_healthy`, which Kubernetes has no direct equivalent for.
*/}}
{{- define "sep.waitContainer" -}}
{{- $ctx := .ctx -}}
- name: wait-for-{{ .dep }}
  image: curlimages/curl:8.10.1
  imagePullPolicy: IfNotPresent
  securityContext:
    runAsNonRoot: true
    runAsUser: 100
    allowPrivilegeEscalation: false
    capabilities:
      drop: ["ALL"]
  command: ["sh", "-c"]
  args:
    - |
      {{- if eq .dep "postgres" }}
      until nc -z {{ include "sep.postgresHost" $ctx }} {{ $ctx.Values.postgres.port }}; do
        echo "waiting for postgres..."; sleep 3;
      done
      {{- else if eq .dep "manticore" }}
      until nc -z {{ include "sep.manticoreHost" $ctx }} {{ $ctx.Values.manticore.httpPort }}; do
        echo "waiting for manticore..."; sleep 3;
      done
      {{- else if eq .dep "ollama-models" }}
      # Not just "is ollama up" -- ai-agents runs a startup smoke test that
      # exits(1) when a required model is absent, so this waits for the models
      # themselves. Without it the pod crash-loops until the model-pull Job
      # finishes, which looks like a failure and is not.
      until curl -fsS http://{{ include "sep.ollamaHost" $ctx }}:{{ $ctx.Values.ollama.port }}/api/tags 2>/dev/null \
            | grep -q '{{ $ctx.Values.config.ollama.generationModel | splitList ":" | first }}'; do
        echo "waiting for ollama models to be pulled..."; sleep 10;
      done
      {{- else }}
      until curl -fsS http://{{ include "sep.fullname" $ctx }}-{{ .dep }}:{{ (index $ctx.Values.services .dep).port }}/health >/dev/null; do
        echo "waiting for {{ .dep }}..."; sleep 3;
      done
      {{- end }}
      echo "{{ .dep }} ready."
{{- end -}}
