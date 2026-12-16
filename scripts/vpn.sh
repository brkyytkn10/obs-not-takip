#!/usr/bin/env bash
# İsteğe bağlı WireGuard VPN: WG_CONFIG secret'ı varsa yalnızca OBS trafiğini
# (obs.yildiz.edu.tr) Türkiye'deki VPN sunucusu üzerinden geçirir. Telegram, GitHub
# vb. diğer her şey doğrudan gider. Config içeriği ASLA log'a yazılmaz.
set -euo pipefail
if [ -z "${WG_CONFIG:-}" ]; then
  echo "WG_CONFIG yok; VPN kullanılmıyor."
  exit 0
fi
OBS_HOST=obs.yildiz.edu.tr
ips=$(getent ahostsv4 "$OBS_HOST" | awk '{print $1}' | sort -u)
[ -n "$ips" ] || { echo "OBS adresi çözülemedi"; exit 1; }
allowed=$(printf '%s/32, ' $ips); allowed=${allowed%, }

sudo apt-get install -y -qq --no-install-recommends wireguard-tools >/dev/null 2>&1 \
  || { sudo apt-get update -qq >/dev/null && sudo apt-get install -y -qq --no-install-recommends wireguard-tools >/dev/null; }

# DNS satırı resolvconf ister ve tüm DNS'i değiştirir; gerekmiyor. AllowedIPs yalnızca OBS.
umask 077
printf '%s\n' "$WG_CONFIG" | tr -d '\r' \
  | sed -E '/^[[:space:]]*(DNS|MTU)[[:space:]]*=/Id; s|^[[:space:]]*\[Interface\][[:space:]]*$|[Interface]\nMTU = '"${WG_MTU:-1280}"'|I; s|^[[:space:]]*AllowedIPs[[:space:]]*=.*|AllowedIPs = '"$allowed"'|I' \
  | sudo tee /etc/wireguard/wg0.conf >/dev/null
grep -qi '^AllowedIPs' <(sudo cat /etc/wireguard/wg0.conf) || { echo "Config'te [Peer]/AllowedIPs yok; geçersiz WG_CONFIG"; exit 1; }

if ! sudo wg-quick up wg0 >/dev/null 2>&1; then
  echo "VPN başlatılamadı (WG_CONFIG geçerli bir WireGuard config mi?)"; exit 1
fi
code=$(curl -sS -o /dev/null --max-time 25 -w '%{http_code}' "https://$OBS_HOST/oibs/std/" 2>"$RUNNER_TEMP/vpn_curl.err" || true)
[ -s "$RUNNER_TEMP/vpn_curl.err" ] && echo "curl: $(head -c 300 "$RUNNER_TEMP/vpn_curl.err")"
if [ "${code:-000}" = "000" ]; then
  echo "VPN açık ama OBS'ye hâlâ ulaşılamıyor (VPN sunucusu Türkiye'de mi?)."
else
  echo "VPN açık; OBS'ye VPN üzerinden ulaşıldı (HTTP $code)."
fi
