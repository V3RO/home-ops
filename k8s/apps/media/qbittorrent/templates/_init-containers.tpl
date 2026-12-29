{{- define "qbittorrent.initContainers" -}}
{{- $env := dict -}}
{{- range .Values.env -}}
{{- $_ := set $env .name .value -}}
{{- end -}}
{{- $iface := required "qbittorrent.networkInterface is required" .Values.qbittorrent.networkInterface -}}
{{- if not (regexMatch "^[a-zA-Z0-9_.-]+$" $iface) }}{{ fail "invalid qbittorrent.networkInterface" }}{{ end -}}
- name: configure-qbittorrent-auth
  image: "{{ .Values.image.repository }}:{{ .Values.image.tag }}"
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  {{- if .Values.qbittorrent.apiKey.enabled }}
  env:
    - name: QBITTORRENT_API_KEY
      valueFrom:
        secretKeyRef:
          name: {{ .Values.qbittorrent.apiKey.secretName }}
          key: {{ .Values.qbittorrent.apiKey.secretKey }}
  {{- end }}
  command:
    - /bin/sh
    - -ec
    - |
      config_dir={{ .Values.persistence.config.mountPath }}/qBittorrent
      config_file=${config_dir}/qBittorrent.conf
      mkdir -p "${config_dir}"
      touch "${config_file}"
      tmp_file=$(mktemp)
      awk -v iface={{ $iface | squote }} -v authBypassEnabled='{{ if .Values.qbittorrent.authBypass.enabled }}true{{ else }}false{{ end }}' -v apiKeyEnabled='{{ if .Values.qbittorrent.apiKey.enabled }}true{{ else }}false{{ end }}' -v trusted='{{ .Values.qbittorrent.authBypass.trustedReverseProxies }}' -v whitelist='{{ .Values.qbittorrent.authBypass.authSubnetWhitelist }}' -v apiKey="${QBITTORRENT_API_KEY}" -v savePath='{{ .Values.qbittorrent.downloads.savePath }}' -v tempPath='{{ .Values.qbittorrent.downloads.tempPath }}' -v excluded='{{ join ", " .Values.qbittorrent.downloads.excludedFileNames }}' '
        function write_settings() {
          if (!wrote_settings) {
            if (authBypassEnabled == "true") {
              print "WebUI\\ReverseProxySupportEnabled=true"
              print "WebUI\\TrustedReverseProxiesList=\"" trusted "\""
              print "WebUI\\AuthSubnetWhitelistEnabled=true"
              # No surrounding quotes: qBittorrent/Qt INI parses a fully
              # quoted multi-entry value as a single invalid subnet.
              print "WebUI\\AuthSubnetWhitelist=" whitelist
            }
            if (apiKeyEnabled == "true") {
              print "WebUI\\APIKey=\"" apiKey "\""
            }
            wrote_settings = 1
          }
        }
        function write_session() {
          if (!wrote_session) {
            print "Session\\Interface=" iface
            print "Session\\InterfaceName=" iface
            print "Session\\InterfaceAddress="
            print "Session\\LSDEnabled=false"
            print "Session\\DefaultSavePath=" savePath
            print "Session\\TempPathEnabled=true"
            print "Session\\TempPath=" tempPath
            if (excluded != "") {
              print "Session\\ExcludedFileNamesEnabled=true"
              print "Session\\ExcludedFileNames=" excluded
            }
            wrote_session = 1
          }
        }
        /^\[/ {
          section = $0
          print
          if (section == "[Preferences]") write_settings()
          if (section == "[BitTorrent]") write_session()
          if (section == "[Network]" && !wrote_network) {
            print "PortForwardingEnabled=false"
            wrote_network = 1
          }
          next
        }
        {
          if (section == "[Network]" && index($0, "PortForwardingEnabled=") == 1) next
          if (section == "[BitTorrent]" && $0 ~ /^Session\\(Interface|InterfaceName|InterfaceAddress|LSDEnabled)=/) next
          if (index($0, "WebUI\\ReverseProxySupportEnabled=") == 1 || index($0, "WebUI\\TrustedReverseProxiesList=") == 1 || index($0, "WebUI\\AuthSubnetWhitelistEnabled=") == 1 || index($0, "WebUI\\AuthSubnetWhitelist=") == 1 || index($0, "WebUI\\APIKey=") == 1) {
            next
          }
          if (section == "[BitTorrent]" && (index($0, "Session\\DefaultSavePath=") == 1 || index($0, "Session\\TempPathEnabled=") == 1 || index($0, "Session\\TempPath=") == 1 || index($0, "Session\\ExcludedFileNames") == 1)) {
            next
          }
          print
        }
        END {
          if (!wrote_settings) {
            print "[Preferences]"
            write_settings()
          }
          if (!wrote_session) {
            print "[BitTorrent]"
            write_session()
          }
          if (!wrote_network) {
            print "[Network]"
            print "PortForwardingEnabled=false"
          }
        }
      ' "${config_file}" > "${tmp_file}"
      mv "${tmp_file}" "${config_file}"
      {{- if .Values.qbittorrent.downloads.categories }}
      {{- $cats := dict }}
      {{- range $name, $path := .Values.qbittorrent.downloads.categories }}
      {{- $_ := set $cats $name (dict "save_path" $path) }}
      {{- end }}
      categories_file=${config_dir}/categories.json
      [ -f "${categories_file}" ] || echo '{}' > "${categories_file}"
      tmp_file=$(mktemp)
      jq --argjson cats '{{ $cats | toJson }}' '. * $cats' "${categories_file}" > "${tmp_file}"
      mv "${tmp_file}" "${categories_file}"
      {{- end }}
      mkdir -p {{ .Values.qbittorrent.downloads.savePath }} {{ .Values.qbittorrent.downloads.tempPath }}{{ range .Values.qbittorrent.downloads.categories }} {{ . }}{{ end }}{{ range .Values.qbittorrent.mediaDirs }} {{ . }}{{ end }}
      chown -R {{ $env.PUID }}:{{ $env.PGID }} {{ .Values.qbittorrent.downloads.savePath }}{{ range .Values.qbittorrent.mediaDirs }} {{ . }}{{ end }}
  volumeMounts:
    - name: config
      mountPath: {{ .Values.persistence.config.mountPath }}
    - name: data
      mountPath: {{ .Values.persistence.data.mountPath }}
- name: gluetun
  image: "{{ .Values.gluetun.image.repository }}:{{ .Values.gluetun.image.tag }}"
  imagePullPolicy: {{ .Values.gluetun.image.pullPolicy }}
  restartPolicy: Always
  securityContext:
    capabilities:
      add:
        - NET_ADMIN
  envFrom:
    - configMapRef:
        name: qbittorrent-gluetun
  env:
    - name: WIREGUARD_PRIVATE_KEY
      valueFrom:
        secretKeyRef:
          name: gluetun-vpn-secret
          key: WIREGUARD_PRIVATE_KEY
  ports:
    - name: http-proxy
      containerPort: 8888
      protocol: TCP
    - name: control
      containerPort: {{ .Values.gluetun.healthCheck.port }}
      protocol: TCP
  startupProbe:
    exec:
      command:
        - /gluetun-entrypoint
        - healthcheck
    initialDelaySeconds: 5
    periodSeconds: 5
    failureThreshold: 30
  livenessProbe:
    exec:
      command:
        - /gluetun-entrypoint
        - healthcheck
    periodSeconds: 30
  readinessProbe:
    exec:
      command:
        - /gluetun-entrypoint
        - healthcheck
    periodSeconds: 10
{{- end -}}
