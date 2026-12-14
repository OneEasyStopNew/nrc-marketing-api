{{- define "nrc.name" -}}nrc-marketing{{- end -}}

{{- define "nrc.labels" -}}
app.kubernetes.io/part-of: nrc-marketing
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ required "image.tag is required (the git commit)" .Values.image.tag | quote }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "nrc.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* Workload names: fixed in an environment that already has them (staging: marketing-api). */}}
{{- define "nrc.apiName" -}}{{ .Values.api.name | default (printf "%s-api" .Release.Name) }}{{- end -}}
{{- define "nrc.workerName" -}}{{ .Values.worker.name | default (printf "%s-worker" .Release.Name) }}{{- end -}}
{{- define "nrc.adSpendSyncName" -}}{{ .Values.adSpendSync.name | default (printf "%s-ad-spend-sync" .Release.Name) }}{{- end -}}
{{- define "nrc.usageReconcileName" -}}{{ .Values.usageReconcile.name | default (printf "%s-usage-reconcile" .Release.Name) }}{{- end -}}
{{- define "nrc.postInsightsName" -}}{{ .Values.postInsights.name | default (printf "%s-post-insights" .Release.Name) }}{{- end -}}
{{- define "nrc.uploadCleanupName" -}}{{ .Values.uploadCleanup.name | default (printf "%s-upload-cleanup" .Release.Name) }}{{- end -}}
{{- define "nrc.analyticsExportSweepName" -}}{{ .Values.analyticsExportSweep.name | default (printf "%s-analytics-export-sweep" .Release.Name) }}{{- end -}}
{{- define "nrc.mediaWorkerName" -}}{{ .Values.mediaWorker.name | default (printf "%s-media-worker" .Release.Name) }}{{- end -}}
{{- define "nrc.policyWorkerName" -}}{{ .Values.policyWorker.name | default (printf "%s-policy-worker" .Release.Name) }}{{- end -}}

{{- define "nrc.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required (the git commit)" .Values.image.tag }}
{{- end -}}

{{/* The media worker's image: the Dockerfile's worker target (ffmpeg), never the API image. */}}
{{- define "nrc.mediaWorkerImage" -}}
{{- $repository := .Values.mediaWorker.image.repository | default .Values.image.repository -}}
{{- $tag := required "mediaWorker.image.tag is required: the worker image (docker build --target worker), e.g. <commit>-worker" .Values.mediaWorker.image.tag -}}
{{- if and (eq $repository .Values.image.repository) (eq $tag .Values.image.tag) -}}
{{- fail "mediaWorker.image is the API image (same repository and tag); the media worker needs the worker image (docker build --target worker), which has ffmpeg" -}}
{{- end -}}
{{ required "image.repository is required" $repository }}:{{ $tag }}
{{- end -}}

{{/* envFrom for one workload: the shared ConfigMap (unless skipped) plus its Secrets. A Secret
in secrets.optional may be absent: the pod starts without it and the app keeps that channel off. */}}
{{- define "nrc.envFrom" -}}
{{- $optional := .root.Values.secrets.optional | default (list) -}}
{{- if not .skipConfig }}
- configMapRef:
    name: {{ .root.Release.Name }}-env
{{- end }}
{{- range .secrets }}
- secretRef:
    name: {{ . }}
    {{- if has . $optional }}
    optional: true
    {{- end }}
{{- end }}
{{- end -}}

{{/* NetworkPolicy egress every workload needs: cluster DNS and Postgres (RDS Proxy). */}}
{{- define "nrc.egressBase" -}}
- to:
    - namespaceSelector:
        matchLabels:
          {{- toYaml .dns.namespaceLabels | nindent 10 }}
      podSelector:
        matchLabels:
          {{- toYaml .dns.podLabels | nindent 10 }}
  ports:
    - {protocol: UDP, port: 53}
    - {protocol: TCP, port: 53}
- to:
    {{- range .postgres.cidrs }}
    - ipBlock: {cidr: {{ . | quote }}}
    {{- end }}
  ports:
    - {protocol: TCP, port: {{ .postgres.port }}}
{{- end -}}
{{/* NetworkPolicy egress for the API and the worker: HTTPS (S3, Secrets Manager, Cognito
JWKS, Bedrock, Higgsfield and its output CDN) and the node's Pod Identity agent (credentials). */}}
{{- define "nrc.egressAws" -}}
- to:
    {{- range .httpsCIDRs }}
    - ipBlock: {cidr: {{ . | quote }}}
    {{- end }}
  ports:
    - {protocol: TCP, port: 443}
{{- if .podIdentityAgent.enabled }}
- to:
    {{- range .podIdentityAgent.cidrs }}
    - ipBlock: {cidr: {{ . | quote }}}
    {{- end }}
  ports:
    - {protocol: TCP, port: {{ .podIdentityAgent.port }}}
{{- end }}
{{- end -}}

{{/* ADS_MODE=simulator keeps every ad object in one API process's memory, so create, activate
and pause must reach the same pod: refuse more than one API replica or an HPA (Vishnu, #111). */}}
{{- define "nrc.adsSimulatorGuard" -}}
{{- if eq (toString (.Values.env.ADS_MODE | default "off")) "simulator" -}}
{{- if .Values.api.hpa.enabled -}}
{{- fail "ADS_MODE=simulator keeps ad objects in one API pod's memory: api.hpa.enabled must be false" -}}
{{- end -}}
{{- if ne (int .Values.api.replicas) 1 -}}
{{- fail (printf "ADS_MODE=simulator keeps ad objects in one API pod's memory: api.replicas must be 1, not %v" .Values.api.replicas) -}}
{{- end -}}
{{- end -}}
{{- end -}}
